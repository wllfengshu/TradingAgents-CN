import { useCallback, useEffect, useMemo, useState } from 'react'
import { Link } from 'react-router-dom'
import {
  Alert,
  Badge,
  Button,
  Card,
  Checkbox,
  Col,
  Collapse,
  DatePicker,
  Divider,
  Drawer,
  Form,
  Input,
  InputNumber,
  Modal,
  Radio,
  Row,
  Select,
  Space,
  Statistic,
  Table,
  Tabs,
  Tag,
  Typography,
  message,
} from 'antd'
import {
  PlayCircleOutlined,
  ReloadOutlined,
  ScheduleOutlined,
} from '@ant-design/icons'
import type { ColumnsType } from 'antd/es/table'
import dayjs from 'dayjs'
import {
  api,
  type FactorEvalDoc,
  type FactorEvalSummary,
  type JobInfo,
  type LightRunResult,
  type VolatilityRunResult,
  type NightlyStatus,
  type TradingTaskKey,
} from '../api'
import {
  UNIVERSE_OPTIONS,
  type UniverseMode,
  validateRange,
} from '../components/RangeUniverseControls'
import TradingTaskCard, { type TradingRunConfig } from '../components/TradingTaskCard'
import { formatDateTime } from '../datetime'

const { Title, Paragraph, Text } = Typography

interface QuoteFormValues {
  code: string
  direction: 'buy' | 'sell'
  price: number
  volume: number
}

interface ManualQuoteResult {
  order_id?: string
  xt_order_id?: number
  order_status?: string
  rejection_reason?: string
  message?: string
}

function fmtCell(v: unknown) {
  if (v == null) return '—'
  if (typeof v === 'number') return Number.isFinite(v) ? v.toFixed(4) : '—'
  return String(v)
}

function jobTagColor(status: string) {
  if (status === 'error') return 'error'
  if (status === 'ok' || status === 'done') return 'success'
  if (status === 'running') return 'processing'
  if (status === 'queued') return 'warning'
  return 'default'
}

function jobStatusLabel(status: string) {
  if (status === 'queued') return 'queued · 排队'
  if (status === 'running') return 'running · 执行'
  if (status === 'ok' || status === 'done') return status
  if (status === 'error') return 'error'
  return status
}

function kindLabel(kind: string) {
  const map: Record<string, string> = {
    'data:ohlcv': '同步日线',
    'data:ohlcv_1d': '同步日线',
    'data:ohlcv_5m': '同步 5 分钟',
    'data:ohlcv_1m': '同步 1 分钟',
    'data:ohlcv_index': '同步指数',
    'data:capital_flow': '同步资金流',
    'data:lhb': '同步龙虎榜',
    'data:sector': '同步板块成分',
    'data:trade_calendar': '同步交易日历',
    'data:precompute': '区间预计算因子',
    'data:nightly': '区间夜间计算任务（无预计算）',
    'scheduler:nightly': '20:00夜间计算',
    'data:factor_eval': '因子测评',
    'data:overnight_backtest': '隔夜回测',
    'data:light_detector': '市场灯色检测',
    'data:volatility_detector': '市场波动检测',
    'scheduler:premarket': '8:00盘前体检',
    'scheduler:trading/intraday': '盘中任务',
    'manual:intraday:regenerate_orders': '盘中任务·重新生成订单并提交',
    'manual:intraday:clear_orders': '盘中任务·清空当天已生成的订单',
    'manual:order:quote': '手动报价·QMT下单',
    'scheduler:trading/postmarket': '18:00盘后复盘',
    'data:task_premarket': '8:00盘前体检（结束日）',
    'data:task_intraday': '9:15~14:55盘中（结束日）',
    'data:task_postmarket': '18:00盘后复盘（结束日）',
    'data:task_nightly': '20:00夜间计算（结束日）',
    backtest: '策略回测',
  }
  return map[kind] || kind
}

// 盘中任务每分钟一拍，是「屏蔽盘中任务」开关唯一针对的 kind。
const INTRADAY_JOB_KIND = 'scheduler:trading/intraday'

function defaultRange(days = 15) {
  const end = dayjs()
  const start = end.subtract(Math.max(1, days) - 1, 'day')
  return { start: start.format('YYYY-MM-DD'), end: end.format('YYYY-MM-DD') }
}

function asRecord(v: unknown): Record<string, unknown> {
  return v && typeof v === 'object' ? (v as Record<string, unknown>) : {}
}

function lightArtifactUrl(runId: string, filename: string) {
  return `/api/data/light-runs/${encodeURIComponent(runId)}/${encodeURIComponent(filename)}`
}

function volatilityArtifactUrl(runId: string, filename: string) {
  return `/api/data/volatility-runs/${encodeURIComponent(runId)}/${encodeURIComponent(filename)}`
}

function volatilityRegimeLabel(regime: string) {
  if (regime === 'low') return '低波'
  if (regime === 'high') return '高波'
  if (regime === 'normal') return '常态'
  return regime
}

function gradeLabel(grade: string) {
  if (grade === 'green') return '绿灯'
  if (grade === 'yellow') return '黄灯'
  if (grade === 'red') return '红灯'
  return grade
}

function gradeTagColor(grade: string) {
  if (grade === 'green') return 'success'
  if (grade === 'yellow') return 'warning'
  if (grade === 'red') return 'error'
  return 'default'
}

// 「状态」字段把 Running/Disabled/Ready 糅在一起，容易被当成"正在跑/没在跑"
// 而看不出"启用/禁用"这个独立维度（Ready 同样表示已启用，只是当前没在跑）。
// 这里单独给一个只回答"定时任务本身开着还是关着"的 Tag，和下面的执行状态
// Tag 分开摆，不用去猜「状态」那一行到底说的是哪件事。
function enabledTag(enabled: boolean | undefined) {
  if (enabled === undefined) return <Tag>未知</Tag>
  return enabled ? <Tag color="success">已启用</Tag> : <Tag color="default">已禁用</Tag>
}

// 2026-12-11 新增：所有异步任务（data:*/scheduler:*/monitor:*/backtest）的
// "详情"抽屉之前只展示 job.logs（受 /api/jobs/{id} 的条数上限约束），没有
// 任何地方指出完整记录落在哪个文件——后端这些任务现在统一把完整路径塞进
// job.result.log_file（见 web/backend/routers/data.py 等），这里优先读那个
// 字段；没有的话（比如任务失败在拿到 log_file 之前就抛了异常）退回扫一遍
// job.logs 里那行"日志文件: ..."，和 OrdersPage.tsx::logFileOf 同一个兜底
// 思路。
function jobLogFileOf(job: JobInfo): string | null {
  const direct = asRecord(job.result).log_file
  if (typeof direct === 'string' && direct) return direct
  const line = (job.logs || []).find((l) => l.includes('日志文件:'))
  if (!line) return null
  const idx = line.indexOf('日志文件:')
  return line.slice(idx + '日志文件:'.length).trim() || null
}

function schedulerExecTag(status: string | null | undefined) {
  const s = status || 'Ready'
  if (s === 'Running') return <Tag color="processing">执行中</Tag>
  if (s === 'Disabled') return <Tag color="default">未启用</Tag>
  return <Tag color="success">待命</Tag>
}

type TriggerKind =
  | 'ohlcv'
  | 'ohlcv_5m'
  | 'ohlcv_1m'
  | 'ohlcv_index'
  | 'capital_flow'
  | 'lhb'
  | 'sector'
  | 'precompute'
  | 'nightly'
  | 'factor_eval'
  | 'overnight_backtest'
  | 'light_detector'
  | 'volatility_detector'
  | 'task_premarket'
  | 'task_intraday'
  | 'task_postmarket'
  | 'task_nightly'

const TRIGGER_META: Record<
  TriggerKind,
  {
    title: string
    blurb: string
    needsUniverse?: boolean
    needsYearHint?: boolean
    // 2026-12-11 新增：隔夜回测的后端只用「结束日」和它所在的年份，上面
    // 选的「开始日」从来没被传给它——选"近 2 日"实际会重新同步/预计算/
    // 测评结束日所在整年（从 1 月 1 日算起）的数据，这是它比预期慢得多的
    // 真正原因。这个字段标记哪些 kind 存在这种"选的区间不等于实际计算
    // 区间"的情况，confirmTrigger 据此多弹一条 Alert 提前说明，不让用户
    // 凭直觉以为选了几天就只算几天。
    ignoresRangeStart?: boolean
    // 「（结束时间）」4 个按钮：只把上方「结束」日期当作任务执行日，
    // 开始日期不参与（确认弹窗、提交参数与成功提示都按这个口径走）。
    endDateOnly?: boolean
    // 真实下单/写库链路，确认弹窗里要额外警示，避免当成模拟回放。
    realRunWarning?: string
  }
> = {
  ohlcv: { title: '同步日线', blurb: '从 stockdb 拉取日线 OHLCV 写入 PostgreSQL。' },
  ohlcv_5m: { title: '同步 5 分钟', blurb: '从 stockdb 拉取 5 分钟 K 线写入 PostgreSQL。' },
  ohlcv_1m: { title: '同步 1 分钟', blurb: '从 stockdb 拉取 1 分钟 K 线写入 PostgreSQL。' },
  ohlcv_index: {
    title: '同步指数',
    blurb: '仅同步沪深300/深成指/创业板/北证50 等指数日线（INDEX_CODES），不拉全市场股票。',
  },
  capital_flow: { title: '同步资金流', blurb: '从 stockdb 拉取个股资金流写入 PostgreSQL。' },
  lhb: {
    title: '同步龙虎榜',
    blurb:
      '从 stockdb 拉取区间内全市场上榜记录（按代码+日期合并买入/卖出/净额）写入 PostgreSQL，供「龙虎榜加分」因子使用；不含机构/游资席位明细。',
  },
  sector: {
    title: '同步板块成分',
    blurb:
      '从 stockdb 拉取板块与成分股写入 PostgreSQL（source=stockdb，当前快照，与上方区间无关）；不覆盖现有 xtquant 名单，不接入定时调度。',
  },
  precompute: {
    title: '区间预计算因子',
    blurb: '按区间滚动计算板块/龙头/合力等因子并落库，供回测与选股直接读。',
  },
  nightly: {
    title: '区间夜间计算任务（无预计算）',
    blurb:
      '把所选区间拆成每个交易日，各跑一遍 20:00 夜间计算任务：数据同步、影子账、完整性抽查等全部照常，唯独跳过因子预计算（因子请用「区间预计算因子」单独跑）。作为异步任务提交，结果在下方「异步任务」。',
    realRunWarning:
      '会按区间内每个交易日真实跑数据同步与影子账写入（pipeline.lock 互斥），只跳过因子预计算这一步；耗时随交易日数量增长。',
  },
  factor_eval: {
    title: '因子测评',
    blurb: '对登记因子做横截面 IC/ICIR 测评；结果写入因子测评表。',
    needsUniverse: true,
  },
  overnight_backtest: {
    title: '隔夜回测',
    blurb:
      '只认「结束日」，默认会重新同步/预计算/测评结束日所在整年（从 1 月 1 日起）的数据，和上面选的开始日、天数无关——这是它比预期慢的主要原因，不是你选的区间变慢了。偏研究流水线，不是单策略详情回测。',
    needsYearHint: true,
    ignoresRangeStart: true,
  },
  light_detector: {
    title: '市场灯色检测',
    blurb:
      '逐日重放红/黄/绿灯状态机（和生产 sentiment.py 同一套沪深300收盘相对120日均线+连续确认天数的逻辑），可出图。',
  },
  volatility_detector: {
    title: '市场波动检测',
    blurb:
      '逐日重放市场波动三档（低波/常态/高波），与生产 book_regime.volatility_brake 同一套逻辑（含 confirm_days 确认，默认与灯色同为 5 个交易日），可出图。',
  },
  // 「以结束日期为准」的 4 个定时任务：和定时调度器同一套执行体，但不改调度器状态。
  task_premarket: {
    title: '8:00盘前体检任务（结束时间）',
    blurb:
      '把「结束」日期当作执行日，按 8:00 定点跑一次盘前体检：读该日影子账快照与前一日夜跑日志，走规则引擎 + AI 判定，报告按该日落盘。',
    endDateOnly: true,
    realRunWarning: '会按所选日期真实调用 AI 与企微推送（达到风险阈值才推），不是模拟。',
  },
  task_intraday: {
    title: '9:15到14:55盘中任务（结束时间）',
    blurb:
      '把「结束」日期当作执行日，按 9:15 首拍跑一次盘中任务：读该日影子账、同步持仓、轮询券商回报并落盘中报告；集合竞价报单/补发/撤挂/避险等 QMT 报单步骤一律跳过。',
    endDateOnly: true,
    realRunWarning:
      '补跑已跳过全部 QMT 报单/撤单步骤，不会真实下单；但仍会连桥读取持仓/行情、轮询券商回报，并覆盖所选日期的盘中报告。定时调度器与「立即跑」的下单链路不受影响。',
  },
  task_postmarket: {
    title: '18:00盘后复盘任务（结束时间）',
    blurb:
      '把「结束」日期当作执行日，按 18:00 定点跑一次盘后复盘：该日委托、影子账、任务状态与新闻 → AI 判定 → 报告/日结摘要/订单回写/日结对账都按该日落库；末尾更新 stockdb 本地行情并同步当日日线与资金流。',
    endDateOnly: true,
    realRunWarning: '会按所选日期写日结摘要、回写订单对账状态并 upsert 当天的日结对账文档；影子账缺失时记为失败且不落对账数据。',
  },
  task_nightly: {
    title: '20:00夜间计算任务（结束时间）',
    blurb:
      '把「结束」日期当作流水线的结束日，按 20:00 定点跑一次六步夜跑流水线（数据同步 → 因子预计算 → 影子账等）；起始日按默认回看天数从结束日回推。',
    endDateOnly: true,
    realRunWarning: '会真实跑数据同步与影子账写入（pipeline.lock 互斥）；与「区间夜间计算任务（无预计算）」的区别是这里只认结束日、且包含因子预计算。',
  },
}

export default function JobsPage() {
  const init = defaultRange(15)
  const [nightly, setNightly] = useState<NightlyStatus | null>(null)
  const [premarket, setPremarket] = useState<NightlyStatus | null>(null)
  const [trading, setTrading] = useState<Record<TradingTaskKey, NightlyStatus | null>>({
    intraday: null,
    postmarket: null,
  })
  const [jobs, setJobs] = useState<JobInfo[]>([])
  const [evals, setEvals] = useState<FactorEvalSummary[]>([])
  const [evalDetail, setEvalDetail] = useState<FactorEvalDoc | null>(null)
  const [jobDetail, setJobDetail] = useState<JobInfo | null>(null)
  const [lightFallback, setLightFallback] = useState<LightRunResult | null>(null)
  const [volFallback, setVolFallback] = useState<VolatilityRunResult | null>(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState('')
  const [start, setStart] = useState(init.start)
  const [end, setEnd] = useState(init.end)
  const [calendarYear, setCalendarYear] = useState(new Date().getFullYear())
  const [calendarYears, setCalendarYears] = useState('')
  const [universeMode, setUniverseMode] = useState<UniverseMode>('funnel')
  const [resultTab, setResultTab] = useState('jobs')
  // 「执行结果 → 异步任务」列表的两个筛选条件。盘中任务每分钟一拍，默认不屏蔽
  // （保留全部记录），需要时勾选即可；任务类型按当前列表实际出现的 kind 动态生成。
  const [hideIntraday, setHideIntraday] = useState(false)
  const [jobKindFilter, setJobKindFilter] = useState<string | null>(null)
  const [quoteOpen, setQuoteOpen] = useState(false)
  const [quoteSubmitting, setQuoteSubmitting] = useState(false)
  const [quoteForm] = Form.useForm<QuoteFormValues>()
  const [lastQuote, setLastQuote] = useState<ManualQuoteResult | null>(null)

  const refresh = useCallback(async () => {
    try {
      setError('')
      const [n, p, j, e, intraday, postmarket] = await Promise.all([
        api.nightlyStatus(),
        api.premarketStatus(),
        api.listJobs(),
        api.listFactorEvals().catch(() => ({ items: [] as FactorEvalSummary[] })),
        api.tradingStatus('intraday').catch(() => null),
        api.tradingStatus('postmarket').catch(() => null),
      ])
      setNightly(n)
      setPremarket(p)
      setTrading({ intraday, postmarket })
      setJobs(j.items)
      setEvals(e.items)
      const calendar = await api.tradeCalendarStatus().catch(() => ({ items: [] }))
      const years = calendar.items.map((item) => item.year)
      setCalendarYears(
        years.length ? `${years[0]}–${years[years.length - 1]}，共 ${years.length} 年` : '尚未同步',
      )
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    }
  }, [])

  async function openEval(id: string) {
    setBusy('eval')
    try {
      setEvalDetail(await api.getFactorEval(id))
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy('')
    }
  }

  const hasRunningEval = evals.some((e) => e.status === 'running')
  const hasRunningJob = jobs.some((j) => j.status === 'queued' || j.status === 'running')

  useEffect(() => {
    void refresh()
    const ms = hasRunningEval || hasRunningJob ? 2500 : 10000
    const t = setInterval(() => void refresh(), ms)
    return () => clearInterval(t)
  }, [refresh, hasRunningEval, hasRunningJob])

  async function actNightly(action: string) {
    setBusy(action)
    try {
      const res = await api.nightlyAction(action)
      if (action === 'run') {
        const accepted = (res as { accepted?: boolean }).accepted
        const msg = (res as { message?: string }).message
        if (accepted === false) {
          message.warning(msg || '夜跑已在执行中')
        } else {
          message.success(msg || '已提交后台执行，见下方执行结果')
          setResultTab('jobs')
        }
      } else {
        message.success(`夜跑调度：${action}`)
      }
      await refresh()
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy('')
    }
  }

  async function actPremarket(action: string) {
    const key = `premarket-${action}`
    setBusy(key)
    try {
      const res = await api.premarketAction(action)
      if (action === 'run') {
        if (res.accepted === false) {
          message.warning(res.message || '盘前体检已在执行中')
        } else {
          message.success(res.message || '已提交后台执行，见下方执行结果')
          setResultTab('jobs')
        }
      } else {
        message.success(action === 'enable' ? '盘前体检已启用' : '盘前体检已禁用')
      }
      await refresh()
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy('')
    }
  }

  function confirmClearIntradayOrders() {
    const today = new Date().toLocaleDateString('sv-SE')
    Modal.confirm({
      title: '清空当天已生成的订单？',
      width: 560,
      content: (
        <Space orientation="vertical" size={10} style={{ width: '100%', marginTop: 8 }}>
          <Text>
            将删除 <Text code>{today}</Text> 在 PostgreSQL <Text code>orders</Text> 里已生成的订单记录、
            当天的调仓回执（<Text code>shadow_receipts</Text>），并重置当日任务守卫
            （9:15 报单 / 9:30 核对 / 买单补发 / 14:00 撤挂 / 14:55 避险）。
          </Text>
          <Text type="warning" strong>
            只删本地记录，不会向券商/QMT 撤单。若当天已有真实委托在途（未成交/部分成交），
            请先在券商端撤单，否则重复生成可能导致重复下单。
          </Text>
          <Text type="secondary" style={{ fontSize: 12 }}>
            清空后不会自动下单；需再点击「重新生成订单并提交」。
          </Text>
        </Space>
      ),
      okText: '确认清空',
      okButtonProps: { danger: true },
      cancelText: '取消',
      onOk: () => actTrading('intraday', 'clear_orders'),
    })
  }

  function currentRegeneratePricing() {
    const now = new Date()
    const mins = now.getHours() * 60 + now.getMinutes()
    const hhmm = `${String(now.getHours()).padStart(2, '0')}:${String(now.getMinutes()).padStart(2, '0')}`
    if (mins >= 9 * 60 + 15 && mins < 9 * 60 + 25) {
      return {
        hhmm, tradable: true, window: '开盘集合竞价（09:15~09:25）',
        desc: '卖单报跌停价、买单报涨停价，统一按开盘价撮合',
      }
    }
    if (mins >= 9 * 60 + 25 && mins < 9 * 60 + 30) {
      return {
        hhmm, tradable: true, window: '竞价后等待开盘（09:25~09:30）',
        desc: '现价限价、买单封顶 min(开盘价,现价)，9:30 连续竞价生效',
      }
    }
    if ((mins >= 9 * 60 + 30 && mins < 11 * 60 + 30) || (mins >= 13 * 60 && mins < 14 * 60 + 57)) {
      return {
        hhmm, tradable: true, window: '连续竞价（09:30~11:30 / 13:00~14:57）',
        desc: '现价限价（依据实时最新价），按对手盘逐笔成交',
      }
    }
    if (mins >= 14 * 60 + 57 && mins < 15 * 60) {
      return {
        hhmm, tradable: true, window: '收盘集合竞价（14:57~15:00）',
        desc: '卖单报跌停价、买单报涨停价，统一按收盘价撮合',
      }
    }
    return {
      hhmm, tradable: false, window: '休市（非可报单时段）',
      desc: '交易所不撮合（11:30~13:00 午休 / 15:00 后 / 09:15 前），后端会拒绝、不生成订单（该次操作会以 error 记入异步任务）',
    }
  }

  function confirmRegenerateIntradayOrders() {
    const today = new Date().toLocaleDateString('sv-SE')
    const pricing = currentRegeneratePricing()
    Modal.confirm({
      title: '重新生成订单并提交？',
      width: 600,
      content: (
        <Space orientation="vertical" size={10} style={{ width: '100%', marginTop: 8 }}>
          <Text>
            将按今天（<Text code>{today}</Text>）的影子账目标重新生成调仓订单，并通过 QMT 桥
            <Text strong> 真实提交委托 </Text>
            （订单号仍为 <Text code>{today.replace(/-/g, '')}-&lt;code&gt;-&lt;B|S&gt;</Text>）。
          </Text>
          <div>
            <Text strong>报价按提交时的时段区分（目的不同，价格不同）：</Text>
            <ul style={{ margin: '6px 0 0', paddingLeft: 20 }}>
              <li>
                <Text>
                  <Text strong>09:15~09:25 开盘集合竞价</Text>：统一按开盘价撮合 →
                  卖单报<Text strong>跌停价</Text>、买单报<Text strong>涨停价</Text>（保成交）；
                </Text>
              </li>
              <li>
                <Text>
                  <Text strong>09:25~09:30 待开盘</Text>：<Text strong>现价限价</Text>，买单封顶 min(开盘价,现价)，9:30 连续竞价生效；
                </Text>
              </li>
              <li>
                <Text>
                  <Text strong>09:30~11:30 / 13:00~14:57 连续竞价</Text>：
                  按对手盘逐笔成交 → <Text strong>现价限价</Text>（依据实时最新价）；
                </Text>
              </li>
              <li>
                <Text>
                  <Text strong>14:57~15:00 收盘集合竞价</Text>：统一按收盘价撮合 →
                  卖单报<Text strong>跌停价</Text>、买单报<Text strong>涨停价</Text>；
                </Text>
              </li>
              <li>
                <Text>
                  <Text strong>11:30~13:00 午休、15:00 后、09:15 前</Text>：不可报单，后端直接拒绝，
                  该次操作仍会以 error 记入「异步任务」。
                </Text>
              </li>
            </ul>
          </div>
          <Text type={pricing.tradable ? 'secondary' : 'danger'} strong>
            当前 {pricing.hhmm} 属于「{pricing.window}」：{pricing.desc}。
          </Text>
          <Text type="secondary" style={{ fontSize: 12 }}>
            实际申报仍受限价风控约束（跌停不买、涨停不卖；行情非当天或无有效涨跌停价时拒单）。
          </Text>
          <Text type="warning">
            这是真实报单，会占用/冻结资金并成交；要求当天订单已清空（否则后端会拒绝）。
          </Text>
          <Text type="secondary" style={{ fontSize: 12 }}>
            先报卖单；买单仅在实时可用现金足够时本拍报出，不足则落 created，由每分钟盘中任务在
            9:25~11:30 窗口按回款自动补发。不推早盘企微。请确认 QMT 桥已部署 quickTrade=1 版本。
          </Text>
        </Space>
      ),
      okText: '确认重新生成并提交',
      cancelText: '取消',
      onOk: () => actTrading('intraday', 'regenerate_orders'),
    })
  }

  async function submitManualQuote() {
    let values: QuoteFormValues
    try {
      values = await quoteForm.validateFields()
    } catch {
      return
    }
    setQuoteSubmitting(true)
    try {
      const res = await api.manualQuote({
        code: String(values.code).trim(),
        direction: values.direction,
        price: Number(values.price),
        volume: Number(values.volume),
      })
      message.success(res.message || `已提交手动报价：${res.order_id || ''}`)
      setLastQuote(res)
      setQuoteOpen(false)
      quoteForm.resetFields()
      setResultTab('jobs')
      await refresh()
    } catch (e) {
      message.error(e instanceof Error ? e.message : String(e))
    } finally {
      setQuoteSubmitting(false)
    }
  }

  async function actTrading(key: TradingTaskKey, action: string) {
    const jobKey = `${key}-${action}`
    setBusy(jobKey)
    try {
      const res = await api.tradingAction(key, action)
      const cn: Record<TradingTaskKey, string> = {
        intraday: '盘中任务（含9:15早盘报单/盘尾避险）',
        postmarket: '盘后复盘',
      }
      if (action === 'run' || action === 'regenerate_orders') {
        if (res.accepted === false) {
          message.warning(res.message || `${cn[key]}已在执行中`)
        } else {
          message.success(res.message || `${cn[key]}已提交后台执行，见下方执行结果`)
          setResultTab('jobs')
        }
      } else if (action === 'clear_orders') {
        message.success(res.message || '已清空当天已生成的订单')
      } else {
        message.success(`${cn[key]}已${action === 'enable' ? '启用' : '禁用'}`)
      }
      await refresh()
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e)
      setError(msg)
      message.error(msg)
    } finally {
      setBusy('')
    }
  }

  function buildExtra(
    kind: TriggerKind,
    rangeStart: string,
    rangeEnd: string,
  ): Record<string, string | number | boolean> {
    const base: Record<string, string | number | boolean> = {
      start: rangeStart,
      end: rangeEnd,
    }
    // 「（结束时间）」只传结束日：后端把 end 当任务执行日，start 完全不参与。
    if (TRIGGER_META[kind].endDateOnly) return { end: rangeEnd }
    if (kind === 'factor_eval') {
      base.universe_mode = universeMode
    }
    if (kind === 'overnight_backtest') {
      base.skip_grid = true
      base.skip_precompute = false
      base.skip_eval = false
      base.eval_year = Number(rangeEnd.slice(0, 4)) || new Date().getFullYear()
    }
    if (kind === 'light_detector' || kind === 'volatility_detector') {
      base.plot = true
    }
    return base
  }

  function confirmTrigger(kind: TriggerKind) {
    const meta = TRIGGER_META[kind]
    // 提交瞬间快照，避免 Modal.onOk 晚触发时读到后来被改掉的 start/end
    const rangeStart = start.trim()
    const rangeEnd = end.trim()
    // 「（结束时间）」只认结束日，不受区间跨度和开始日期影响；其余按钮照旧校验区间。
    const rangeErr = meta.endDateOnly
      ? (/^\d{4}-\d{2}-\d{2}$/.test(rangeEnd) && Number.isFinite(Date.parse(rangeEnd))
          ? ''
          : '请指定有效的结束日期')
      : validateRange(rangeStart, rangeEnd)
    if (rangeErr) {
      setError(rangeErr)
      return
    }
    const daySpan =
      Math.round((Date.parse(rangeEnd) - Date.parse(rangeStart)) / 86400000) + 1
    const modeLabel =
      UNIVERSE_OPTIONS.find((o) => o.value === universeMode)?.label || universeMode
    // 结束日所在年份的 1 月 1 日——overnight_backtest 真正会用到的起点，
    // 和上面选的开始日无关（见 TRIGGER_META.ignoresRangeStart 的说明）。
    const actualYearStart = `${rangeEnd.slice(0, 4)}-01-01`
    Modal.confirm({
      title: `确认提交：${meta.title}`,
      width: 480,
      content: (
        <Space orientation="vertical" size={8} style={{ width: '100%', marginTop: 8 }}>
          <Text type="secondary">{meta.blurb}</Text>
          <div className="kv-row">
            <Text type="secondary">
              {meta.endDateOnly ? '你选的区间（只有结束日生效）' : meta.ignoresRangeStart ? '你选的区间（不会被实际使用）' : '区间'}
            </Text>
            <Text>
              <Text code>
                {rangeStart} ~ {rangeEnd}
              </Text>
              <Text type="secondary" style={{ marginLeft: 8 }}>
                共 {daySpan} 个自然日
              </Text>
            </Text>
          </div>
          {meta.endDateOnly && (
            <Alert
              type="info"
              showIcon
              style={{ margin: '4px 0' }}
              title="以「结束」日期为准"
              description={`把 ${rangeEnd} 当作该任务的执行日（时刻取任务自身的定点时间）；影子账、委托、报告、日结摘要与对账落库都按这一天取数。上面的「开始」日期与天数不参与。`}
            />
          )}
          {meta.realRunWarning && (
            <Alert
              type="warning"
              showIcon
              style={{ margin: '4px 0' }}
              title="真实执行链路"
              description={meta.realRunWarning}
            />
          )}
          {meta.ignoresRangeStart && (
            <Alert
              type="warning"
              showIcon
              style={{ margin: '4px 0' }}
              title="实际计算区间与上面选的开始日无关"
              description={
                <>
                  这个任务只用「结束日」，会按它所在的年份重新同步 OHLCV、预计算因子、跑
                  IC 测评，实际区间是{' '}
                  <Text code>
                    {actualYearStart} ~ {rangeEnd}
                  </Text>
                  。选"近 2 日"不会只算 2 天，耗时取决于这个整年区间的长度。
                </>
              }
            />
          )}
          {meta.needsUniverse && (
            <div className="kv-row">
              <Text type="secondary">宇宙</Text>
              <Text>{modeLabel}</Text>
            </div>
          )}
          {meta.needsYearHint && (
            <Text type="secondary" style={{ fontSize: 12 }}>
              隔夜回测脚本会以结束日所在年（{rangeEnd.slice(0, 4)}）作为研究年份参数。
            </Text>
          )}
        </Space>
      ),
      okText: '提交任务',
      cancelText: '取消',
      onOk: async () => {
        setBusy(kind)
        try {
          const res = await api.triggerData(kind, buildExtra(kind, rangeStart, rangeEnd))
          message.success(
            meta.endDateOnly
              ? `已提交 ${meta.title} · 结束日 ${rangeEnd} · job ${res.job_id}`
              : `已提交 ${meta.title} · ${rangeStart}~${rangeEnd}（${daySpan} 日）· job ${res.job_id}`,
          )
          setResultTab('jobs')
          await refresh()
        } catch (e) {
          setError(e instanceof Error ? e.message : String(e))
          throw e
        } finally {
          setBusy('')
        }
      },
    })
  }

  // 任务类型选项只列当前列表里真实出现过的 kind，并带上条数，避免给出一堆
  // 永远筛不出结果的静态选项；按条数降序，盘中任务这类高频类型自然靠前。
  const jobKindOptions = useMemo(() => {
    const counts = new Map<string, number>()
    for (const j of jobs) counts.set(j.kind, (counts.get(j.kind) || 0) + 1)
    return [...counts.entries()]
      .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))
      .map(([kind, n]) => ({ value: kind, label: `${kindLabel(kind)} (${n})` }))
  }, [jobs])

  const filteredJobs = useMemo(
    () =>
      jobs.filter((j) => {
        if (hideIntraday && j.kind === INTRADAY_JOB_KIND) return false
        if (jobKindFilter && j.kind !== jobKindFilter) return false
        return true
      }),
    [jobs, hideIntraday, jobKindFilter],
  )

  // 刷新后选中的类型可能已从列表消失，避免 Select 挂着一个不在选项里的值。
  useEffect(() => {
    if (jobKindFilter && !jobKindOptions.some((o) => o.value === jobKindFilter)) {
      setJobKindFilter(null)
    }
  }, [jobKindOptions, jobKindFilter])

  const hasJobFilter = hideIntraday || !!jobKindFilter
  const queuedCount = jobs.filter((j) => j.status === 'queued').length
  const runningCount = jobs.filter((j) => j.status === 'running').length
  const running = queuedCount + runningCount
  const failed = jobs.filter((j) => j.status === 'error').length
  const nightlyOk = nightly?.status && !/disabled|error|fail/i.test(String(nightly.status))
  const premarketOk = premarket?.status && !/disabled|error|fail/i.test(String(premarket.status))

  // 交易时段 4 张卡片：有报告产物的才展开「最近一份报告」折叠项，标题按任务区分。
  // 7 个定时任务同一做法：任务收口写 output/<key>/<交易日>.md，状态接口
  // 统一返回 latest_report，卡片统一折叠展示（盘前/夜跑卡片见下方各自 Collapse）。
  const reportLabels: Partial<Record<TradingTaskKey, string>> = {
    intraday: '最近一份盘中报告',
    postmarket: '最近一份复盘报告',
  }

  // 交易时段定时任务的「立即跑」确认弹窗内容，样式与夜跑/盘前一致。
  const tradingRunConfigs: Record<TradingTaskKey, TradingRunConfig> = {
    intraday: {
      title: '立即跑一次盘中任务？',
      intro:
        '09:15~14:59 每分钟一拍 + 15:01 收盘回报核对拍，含原 9:15 早盘任务。9:15~9:25 首拍：读影子账校验 signal 后，在开盘集合竞价用宽价报单（卖报跌停、买报涨停，按开盘价成交；现金不足的买单只落库 created）。9:25 首拍补发现金不足买单第一批（静默期柜台预埋），9:30 开盘后再补第二批（回款到位、行情更准），之后 09:25~11:30 每拍按权重补发、退避重试、失败告警。9:30 起浮盈保护卖出。14:00~14:55 首拍午盘撤挂；14:55~14:59 盘尾避险（撤全部未成交单 + 全现金买 511090，成功即收口，失败窗口内每分钟重试）；15:01 只轮询券商回报，把 15:00 收盘集合竞价成交收敛进本地账本，不下单也不覆盖当天盘中报告。跑完推企微。',
      params: [
        { label: '触发频率', value: '09:15~14:59 每分钟 + 15:01 回报核对' },
        { label: '9:15 首拍', value: '集合竞价宽价报单（卖跌停/买涨停，按开盘价成交）' },
        { label: '9:25 首批', value: '补 created 早盘买单（静默期柜台预埋）' },
        { label: '9:30', value: '进柜台核对 + 补发第二批（再按权重重试至 11:30）' },
        { label: '14:00 首拍', value: '午盘撤挂（未成交撤单 + 限价重挂）' },
        { label: '14:55~14:59 窗口', value: '盘尾避险：撤全部未成交单 + 全现金买 511090（成功即收口，失败窗口内逐分钟重试）' },
        { label: '15:01 核对拍', value: '只轮询券商回报，收敛 15:00 收盘集合竞价成交状态' },
        { label: '常驻', value: '9:30 起浮盈保护卖出（INTRADAY- 订单号）' },
      ],
      steps: [
        '读影子账；同步持仓；轮询券商回报',
        '【9:15~9:25 首拍】读影子账校验 → 集合竞价宽价报单；现金不足的买单落 created',
        '【9:25 首批】补 created 早盘买单（静默期预埋），按权重排序',
        '【9:30 首拍】9:15 进柜台核对 + 补发第二批；此后窗口内退避重试至 11:30',
        '【14:00~14:55 首拍】午盘撤挂（noon_resubmit）',
        '9:30 起浮盈保护触发则提交风控卖出',
        '【14:55~14:59 窗口】撤销今日未成交委托 → 全现金按现价整手买入 511090（成功即收口，失败窗口内重试）',
        '写本拍盘中报告（含集合竞价/补发/盘尾概要）；集合竞价报告另见 output/morning/',
      ],
      warning:
        '9:15 报单在集合竞价：报价只决定能否成交、不决定成交价，开盘封板时可能不成交或按板价成交。9:15 报单与补发真实下单；同日重复「立即跑」走 order_id 幂等。14:00 后手动跑若当日未撤挂会顺带撤挂；14:55~15:00 手动跑若当日未盘尾避险会撤销未成交单并用掉全部可用现金买国债。切勿重复狂点。',
      footer: '原 9:15 早盘、14:56 盘尾任务均已并入本任务。日志：logs/trading_intraday/<日期>.log；集合竞价明细另见 output/morning/、午盘见 output/noon/。',
    },
    postmarket: {
      title: '立即跑18:00盘后复盘？',
      intro:
        '收集今天各定时任务的执行情况、当天影子账目标、今日委托结果、系统日志与财经快讯，交给 AI 判断有没有问题，风险达到阈值才发企微；写本地复盘报告，然后确保 stockdb 本地服务已启动，最后复用夜跑逻辑更新 stockdb 本地行情并同步当日日线与资金流。',
      params: [
        { label: '影子账', value: '当天 shadow/{今天}.json（与 9:15 早盘同一文件）' },
        { label: 'AI 判定', value: 'risk_level ≥ medium 才推企微' },
        { label: '报告', value: 'output/postmarket/<日期>.md / .json' },
      ],
      steps: [
        '收集 8:00 / 9:15~14:55 盘中（含集合竞价报单、9:25 补发、14:00 撤挂、14:55 盘尾避险）/ 18:00 各任务今日运行情况',
        '读取当天影子账目标持仓（对照今日委托）',
        '统计今日委托（状态/方向/国债买入笔数）',
        '收集系统报错与财经快讯',
        '交给 AI 分析，达到阈值推企微；写本地复盘报告与日结对账',
        '启动 stockdb 本地服务（D:\\stockdb\\stockdb.exe，确保 7899 端口就绪）',
        '更新 stockdb 本地行情（数据更新.exe）',
        '同步日线 OHLCV（stockdb → PostgreSQL）',
        '同步资金流（stockdb → PostgreSQL）',
      ],
      footer: '提交后会出现在下方「执行结果」；完整日志 logs/postmarket_review/<日期>.log。同步步骤复用 20:00 夜跑实现，20:00 夜跑会再全量跑一次并做硬校验。',
    },
  }

  const jobColumns: ColumnsType<JobInfo> = useMemo(
    () => [
      {
        title: '状态',
        width: 96,
        render: (_, j) => <Tag color={jobTagColor(j.status)}>{jobStatusLabel(j.status)}</Tag>,
      },
      {
        title: '任务',
        render: (_, j) => (
          <div>
            <Text strong>{kindLabel(j.kind)}</Text>
            <div>
              <Text type="secondary" code style={{ fontSize: 12 }}>
                {j.id}
              </Text>
            </div>
          </div>
        ),
      },
      {
        title: '结果',
        width: 260,
        render: (_, j) => {
          const result = asRecord(j.result)
          const evalId = typeof result.eval_id === 'string' ? result.eval_id : ''
          const backtestId =
            typeof result.backtest_id === 'string' ? result.backtest_id : ''
          const runId = typeof result.run_id === 'string' ? result.run_id : ''
          const isLight = j.kind === 'data:light_detector'
          const isVol = j.kind === 'data:volatility_detector'
          const counts = asRecord(result.grade_counts)
          const regimeCounts = asRecord(result.regime_counts)
          const latest = asRecord(result.latest)
          const hasDetectorRunId =
            j.kind === 'data:light_detector' || j.kind === 'data:volatility_detector'
          if (
            !evalId &&
            !backtestId &&
            !runId &&
            j.status !== 'ok' &&
            j.status !== 'done'
          ) {
            return <Text type="secondary">—</Text>
          }
          return (
            <Space orientation="vertical" size={2}>
              {evalId && (
                <Button
                  type="link"
                  size="small"
                  style={{ padding: 0 }}
                  onClick={() => void openEval(evalId)}
                >
                  查看测评 {evalId.slice(0, 8)}…
                </Button>
              )}
              {backtestId && (
                <Link to={`/research/backtests/${backtestId}`}>
                  回测 {backtestId.slice(0, 8)}…
                </Link>
              )}
              {runId && isLight && (
                <>
                  <Text style={{ fontSize: 12 }}>
                    绿灯 {Number(counts.green) || 0} · 黄灯 {Number(counts.yellow) || 0} · 红灯{' '}
                    {Number(counts.red) || 0}
                  </Text>
                  {typeof latest.grade === 'string' && (
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      末日 {String(latest.trade_date || '')} · {gradeLabel(latest.grade)}
                    </Text>
                  )}
                  <Button type="link" size="small" style={{ padding: 0 }} onClick={() => setJobDetail(j)}>
                    查看图表 / CSV
                  </Button>
                </>
              )}
              {runId && isVol && (
                <>
                  <Text style={{ fontSize: 12 }}>
                    低波 {Number(regimeCounts.low) || 0} · 常态 {Number(regimeCounts.normal) || 0} · 高波{' '}
                    {Number(regimeCounts.high) || 0}
                  </Text>
                  {typeof latest.volatility_regime === 'string' && (
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      末日 {String(latest.trade_date || '')} ·{' '}
                      {volatilityRegimeLabel(String(latest.volatility_regime))}
                    </Text>
                  )}
                  <Button type="link" size="small" style={{ padding: 0 }} onClick={() => setJobDetail(j)}>
                    查看图表 / CSV
                  </Button>
                </>
              )}
              {!evalId &&
                !backtestId &&
                !runId &&
                hasDetectorRunId &&
                (j.status === 'ok' || j.status === 'done') && (
                  <Button type="link" size="small" style={{ padding: 0 }} onClick={() => setJobDetail(j)}>
                    查看最近产物
                  </Button>
                )}
              {!evalId &&
                !backtestId &&
                !runId &&
                !hasDetectorRunId &&
                (j.status === 'ok' || j.status === 'done') && (
                  <Text type="secondary">已完成</Text>
                )}
            </Space>
          )
        },
      },
      {
        title: '开始 / 结束时间',
        width: 200,
        render: (_, j) => (
          <div style={{ fontSize: 12, lineHeight: 1.5 }}>
            <div>
              <Text type="secondary">开始 </Text>
              <Text type="secondary">{formatDateTime(j.started_at || j.created_at) || '—'}</Text>
            </div>
            <div>
              <Text type="secondary">结束 </Text>
              <Text type="secondary">{formatDateTime(j.finished_at) || '—'}</Text>
            </div>
          </div>
        ),
      },
      {
        title: '',
        width: 160,
        render: (_, j) => {
          const canAbort =
            (j.status === 'queued' || j.status === 'running') && !j.abort_requested
          const aborting =
            !!j.abort_requested && (j.status === 'queued' || j.status === 'running')
          return (
            <Space size={4}>
              <Button size="small" onClick={() => setJobDetail(j)}>
                详情
              </Button>
              {aborting && <Tag color="warning">终止中</Tag>}
              {canAbort && (
                <Button
                  size="small"
                  danger
                  disabled={!!busy}
                  onClick={() => {
                    Modal.confirm({
                      title: '终止任务？',
                      content: `${kindLabel(j.kind)}（${j.id}）将标记终止，当前批次结束后停止（非强杀）。`,
                      okText: '终止',
                      okButtonProps: { danger: true },
                      cancelText: '取消',
                      onOk: async () => {
                        setBusy(`abort:${j.id}`)
                        try {
                          await api.abortJob(j.id)
                          message.success('已请求终止')
                          await refresh()
                        } catch (e) {
                          setError(e instanceof Error ? e.message : String(e))
                          throw e
                        } finally {
                          setBusy('')
                        }
                      },
                    })
                  }}
                >
                  终止
                </Button>
              )}
            </Space>
          )
        },
      },
    ],
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [busy],
  )

  const evalColumns: ColumnsType<FactorEvalSummary> = [
    {
      title: '状态',
      width: 90,
      render: (_, ev) => {
        const st = ev.status || 'ok'
        const color = st === 'error' ? 'error' : st === 'running' ? 'processing' : 'success'
        const label = st === 'running' ? '进行中' : st === 'error' ? '失败' : '完成'
        return <Tag color={color}>{label}</Tag>
      },
    },
    {
      title: '因子',
      render: (_, ev) =>
        ev.layer && ev.field ? (
          <Text code>
            {ev.layer}.{ev.field}
          </Text>
        ) : (
          '批量'
        ),
    },
    {
      title: '进度',
      render: (_, ev) =>
        ev.progress || (ev.done != null && ev.total != null ? `${ev.done}/${ev.total}` : '—'),
    },
    {
      title: '区间',
      render: (_, ev) => (
        <Text code>
          {ev.start || '—'} ~ {ev.end || '—'}
        </Text>
      ),
    },
    { title: '宇宙', dataIndex: 'universe_mode', render: (v) => v || '—' },
    {
      title: '行数',
      dataIndex: 'row_count',
      width: 80,
      render: (v) => <Text code>{v ?? '—'}</Text>,
    },
    {
      title: '时间',
      render: (_, ev) => <Text type="secondary">{formatDateTime(ev.updated_at || ev.created_at)}</Text>,
    },
    {
      title: '',
      width: 88,
      render: (_, ev) => (
        <Button size="small" loading={busy === 'eval'} onClick={() => void openEval(ev.id)}>
          {ev.status === 'running' ? '看进度' : '查看'}
        </Button>
      ),
    },
  ]

  const detailColumns: ColumnsType<Record<string, unknown>> = [
    { title: 'layer', dataIndex: 'layer', render: fmtCell },
    { title: 'field', dataIndex: 'field', render: (v) => <Text code>{fmtCell(v)}</Text> },
    { title: 'Rank_IC', dataIndex: 'Rank_IC_Mean', render: (v) => <Text code>{fmtCell(v)}</Text> },
    { title: 'ICIR', dataIndex: 'Rank_ICIR', render: (v) => <Text code>{fmtCell(v)}</Text> },
    { title: 'Score', dataIndex: 'Total_Score', render: (v) => <Text code>{fmtCell(v)}</Text> },
    { title: 'Grade', dataIndex: 'Grade', render: fmtCell },
  ]

  const jobResult = asRecord(jobDetail?.result)
  const isLightJob = jobDetail?.kind === 'data:light_detector'
  const isVolJob = jobDetail?.kind === 'data:volatility_detector'
  const lightMerged = {
    ...asRecord(lightFallback),
    ...jobResult,
  }
  const lightRunId = isLightJob
    ? (typeof jobResult.run_id === 'string' && jobResult.run_id) ||
      (typeof lightFallback?.run_id === 'string' ? lightFallback.run_id : '')
    : ''
  const lightCounts = asRecord(lightMerged.grade_counts)
  const lightLatest = asRecord(lightMerged.latest)
  const lightPreview = Array.isArray(lightMerged.preview)
    ? (lightMerged.preview as Record<string, unknown>[])
    : []
  const volMerged = {
    ...asRecord(volFallback),
    ...jobResult,
  }
  const volRunId = isVolJob
    ? (typeof jobResult.run_id === 'string' && jobResult.run_id) ||
      (typeof volFallback?.run_id === 'string' ? volFallback.run_id : '')
    : ''
  const volCounts = asRecord(volMerged.regime_counts)
  const volLatest = asRecord(volMerged.latest)
  const volPreview = Array.isArray(volMerged.preview)
    ? (volMerged.preview as Record<string, unknown>[])
    : []

  useEffect(() => {
    if (!isLightJob) {
      setLightFallback(null)
      return
    }
    const result = asRecord(jobDetail?.result)
    if (typeof result.run_id === 'string' && result.run_id) {
      setLightFallback(null)
      return
    }
    let alive = true
    void (async () => {
      try {
        const latest = await api.latestLightRun()
        if (alive) setLightFallback(latest)
      } catch {
        if (alive) setLightFallback(null)
      }
    })()
    return () => {
      alive = false
    }
  }, [jobDetail, isLightJob])

  useEffect(() => {
    if (!isVolJob) {
      setVolFallback(null)
      return
    }
    const result = asRecord(jobDetail?.result)
    if (typeof result.run_id === 'string' && result.run_id) {
      setVolFallback(null)
      return
    }
    let alive = true
    void (async () => {
      try {
        const latest = await api.latestVolatilityRun()
        if (alive) setVolFallback(latest)
      } catch {
        if (alive) setVolFallback(null)
      }
    })()
    return () => {
      alive = false
    }
  }, [jobDetail, isVolJob])

  return (
    <div className="page-stack">
      <div className="page-hero">
        <div>
          <Text type="secondary" className="page-kicker">
            运维
          </Text>
          <Title level={2} style={{ margin: '4px 0 8px' }}>
            任务与夜跑
          </Title>
          <Paragraph type="secondary" style={{ marginBottom: 0 }}>
            API 进程里挂着完整交易日的闹钟：盘前体检 {premarket?.schedule || '08:00'}、盘中 09:15~14:59（含 9:15 集合竞价报单、9:25/9:30 补发、14:00 午盘撤挂与 14:55~14:59 盘尾避险窗口）、盘后复盘 18:00、夜间计算 {nightly?.schedule || '20:00'}。下面也可以按区间手动触发同步和测评。
          </Paragraph>
        </div>
        <Button icon={<ReloadOutlined />} disabled={!!busy} onClick={() => void refresh()}>
          刷新
        </Button>
      </div>

      {error && <Alert type="error" showIcon closable title={error} onClose={() => setError('')} />}

      <Row gutter={[12, 12]}>
        <Col xs={24} sm={8}>
          <Card className="stat-card">
            <Text type="secondary">定时任务</Text>
            <div style={{ marginTop: 8 }}>
              <div>
                <Badge status={premarketOk ? 'success' : 'warning'} />
                <Text>
                  {' '}
                  盘前 {premarket?.schedule || '08:00'} · {premarket?.status || '—'}
                </Text>
              </div>
              <div>
                <Badge status={nightlyOk ? 'success' : 'warning'} />
                <Text>
                  {' '}
                  夜跑 {nightly?.schedule || '20:00'} · {nightly?.status || '—'}
                </Text>
              </div>
            </div>
            <Text type="secondary" style={{ fontSize: 12 }}>
              下次盘前 {premarket?.next_run || '—'} · 下次夜跑 {nightly?.next_run || '—'}
            </Text>
          </Card>
        </Col>
        <Col xs={24} sm={8}>
          <Card className="stat-card">
            <Statistic title="进行中任务" value={running} />
            <Text type="secondary" style={{ fontSize: 12 }}>
              排队 {queuedCount} · 执行 {runningCount}
            </Text>
          </Card>
        </Col>
        <Col xs={24} sm={8}>
          <Card className="stat-card">
            <Statistic title="失败任务" value={failed} />
            <Text type="secondary" style={{ fontSize: 12 }}>
              近期 error
            </Text>
          </Card>
        </Col>
      </Row>

      <Card
        className="panel-card"
        title={
          <Space>
            <ScheduleOutlined />
            8:00盘前体检任务
          </Space>
        }
      >
        <Paragraph style={{ marginTop: 0 }}>
          同样挂在 API 进程里，默认 {premarket?.schedule || '08:00'}（早于开盘集合竞价）。
          到点读取<strong>当天</strong>影子账（<Text code>{'shadow/{当天}.json'}</Text>，由前一自然日 20:00
          夜跑写入，文件名 trade_date 为当天），并附带策略摘要与 <Text code>signal_trade_date</Text> 上下文。
          系统健康采集含 web/QMT 桥当日报错、交易定时任务状态；夜跑日志读<strong>前一天</strong>
          <Text code>{'logs/nightly_pipeline/{前一天}.log'}</Text>（按<strong>执行当晚</strong>日期命名），其中 ERROR
          仅展示<strong>最后一次「每晚流水线结束 ok=True」之后</strong>的段落，避免陈旧噪音。
          先做<strong>规则引擎</strong>（pass/warn/fail，并给出 <Text code>risk_floor</Text> 下限），再结合财经快讯交给 AI；
          AI 判定的风险等级不得低于 <Text code>risk_floor</Text>。分析成功后会<strong>一律推送企微</strong>（可用
          <Text code>--no-push</Text> 关闭）；本地 Markdown/JSON 报告每次都会写。本任务只做开盘前体检与告警，
          <strong>不代替</strong> 9:15 集合竞价报单与执行报告（后者并入「盘中任务」卡片，明细见 output/morning/）。
        </Paragraph>
        <div style={{ marginBottom: 12 }}>
          <Text type="secondary" style={{ marginRight: 8 }}>
            当前定时任务状态：
          </Text>
          <Space size={6}>
            {enabledTag(premarket?.enabled)}
            {schedulerExecTag(premarket?.status)}
          </Space>
        </div>
        <Row gutter={[12, 12]}>
          <Col xs={24} md={12}>
            {[
              { k: '上次运行', v: premarket?.last_run || '—' },
              { k: '上次结果', v: premarket?.last_status || '—' },
              { k: '上次信息', v: premarket?.last_message || '—' },
              { k: '下次运行', v: premarket?.next_run || '—' },
            ].map((item) => (
              <div className="kv-row" key={item.k}>
                <Text type="secondary">{item.k}</Text>
                <Text code style={{ maxWidth: '70%', textAlign: 'right' }}>
                  {item.v}
                </Text>
              </div>
            ))}
            <Space wrap style={{ marginTop: 12 }}>
              <Button
                type="primary"
                icon={<PlayCircleOutlined />}
                loading={busy === 'premarket-run'}
                disabled={!!busy && busy !== 'premarket-run'}
                onClick={() => {
                  // 与 premarket_review._run_collected：shadow=calendar_today，logs=calendar_yesterday
                  const shadowDay = dayjs().format('YYYY-MM-DD')
                  const logDay = dayjs().subtract(1, 'day').format('YYYY-MM-DD')
                  const newsLimit = 20
                  Modal.confirm({
                    title: '立即跑盘前体检？',
                    width: 560,
                    content: (
                      <Space orientation="vertical" size={10} style={{ width: '100%', marginTop: 8 }}>
                        <Text>
                          按当前时刻立即跑完整盘前体检流程，会调用真实 AI 与（默认）真实企微。
                          本地报告无论如何都会写一份；不会触发 9:15 集合竞价报单。
                        </Text>
                        <div>
                          <Text strong>参数</Text>
                          <div className="kv-row">
                            <Text type="secondary">影子账文件</Text>
                            <Text code>shadow/{shadowDay}.json</Text>
                          </div>
                          <div className="kv-row">
                            <Text type="secondary">夜跑日志（执行当晚日期）</Text>
                            <Text code>logs/nightly_pipeline/{logDay}.log</Text>
                          </div>
                          <div className="kv-row">
                            <Text type="secondary">财经快讯条数</Text>
                            <Text code>{newsLimit} 条</Text>
                          </div>
                          <div className="kv-row">
                            <Text type="secondary">企微推送</Text>
                            <Text code>分析成功即全量推送（可配置 no-push）</Text>
                          </div>
                        </div>
                        <div>
                          <Text strong>将依次执行</Text>
                          <ol style={{ margin: '8px 0 0', paddingLeft: 20 }}>
                            <li>
                              读取当天影子账、策略摘要与 signal 交易日；缺影子文件则失败
                            </li>
                            <li>
                              采集系统健康（web/QMT 桥、交易定时任务状态）及夜跑日志 ERROR
                              （锚定在最后一次「每晚流水线结束 ok=True」之后）
                            </li>
                            <li>规则引擎评估（pass/warn/fail，产出 risk_floor）</li>
                            <li>收集财经快讯并交给 AI；风险等级不得低于 risk_floor</li>
                            <li>成功则推送企微；报告含 strategy_readout、rules、premarket_actions 等</li>
                          </ol>
                        </div>
                        <Text type="secondary" style={{ fontSize: 12 }}>
                          提交后会出现在下方「执行结果」；本卡「调度日志」跟最新落盘文件。
                        </Text>
                      </Space>
                    ),
                    okText: '开始执行',
                    cancelText: '取消',
                    onOk: () => actPremarket('run'),
                  })
                }}
              >
                立即跑
              </Button>
              <Button
                disabled={!!busy}
                loading={busy === 'premarket-enable'}
                onClick={() => void actPremarket('enable')}
              >
                启用
              </Button>
              <Button
                disabled={!!busy}
                loading={busy === 'premarket-disable'}
                onClick={() => void actPremarket('disable')}
              >
                禁用
              </Button>
            </Space>
          </Col>
          <Col xs={24} md={12}>
            <Collapse
              size="small"
              items={[
                {
                  key: 'report',
                  label: '最近一份盘前报告',
                  children: (
                    <pre className="mono job-pre" style={{ maxHeight: 320 }}>
                      {(premarket?.latest_report || '').trim() || '暂无报告'}
                    </pre>
                  ),
                },
                {
                  key: 'logs',
                  label: '调度日志预览（最近 100 行）',
                  children: (
                    <>
                      {premarket?.log_file && (
                        <div style={{ marginBottom: 8 }}>
                          <Text type="secondary">完整日志文件：</Text>
                          <Text code copyable style={{ fontSize: 12 }}>
                            {premarket.log_file}
                          </Text>
                        </div>
                      )}
                      <pre className="mono job-pre" style={{ maxHeight: 320 }}>
                        {(premarket?.logs || []).join('\n') || '暂无日志'}
                      </pre>
                    </>
                  ),
                },
              ]}
            />
          </Col>
        </Row>
      </Card>

      {([
        {
          key: 'intraday' as const,
          title: '9:15到14:59盘中任务',
          blurb:
            '09:15~14:59 每分钟一拍，原 9:15 早盘与 14:56 盘尾任务均已并入。9:15~9:25 首拍读影子账校验 signal，开盘集合竞价宽价报单（卖报跌停、买报涨停，按开盘价成交；现金不足的买单只落库 created）。9:25 首拍补发第一批（静默期预埋）、9:30 补第二批并核对进柜台，之后按权重补发至 11:30。9:30 起浮盈保护。14:00~14:55 首拍午盘撤挂（报告 output/noon/）；14:55~14:59 盘尾避险窗口（撤全部未成交单 + 全现金买 511090，成功即收口，窗口内每分钟重试）。集合竞价明细见 output/morning/。',
        },
        {
          key: 'postmarket' as const,
          title: '18:00盘后复盘任务',
          blurb:
            '每个交易日 18:00 触发：收集今天各任务执行情况 + 当天影子账目标 + 今日委托 + 系统日志 + 财经快讯，交给 AI 分析，达到阈值发企微；最后更新 stockdb 本地行情、同步当日日线 OHLCV 与资金流到 PostgreSQL。',
        },
      ]).map((t) => (
        <TradingTaskCard
          key={t.key}
          taskKey={t.key}
          title={t.title}
          blurb={t.blurb}
          status={trading[t.key]}
          busy={busy}
          runConfig={tradingRunConfigs[t.key]}
          onAction={(key, action) => void actTrading(key, action)}
          extraActions={
            t.key === 'intraday' ? [
              <Button
                key="clear-orders"
                danger
                loading={busy === 'intraday-clear_orders'}
                disabled={!!busy && busy !== 'intraday-clear_orders'}
                onClick={confirmClearIntradayOrders}
              >
                清空当天已生成的订单
              </Button>,
              <Button
                key="regenerate-orders"
                type="primary"
                loading={busy === 'intraday-regenerate_orders'}
                disabled={!!busy && busy !== 'intraday-regenerate_orders'}
                onClick={confirmRegenerateIntradayOrders}
              >
                重新生成订单并提交
              </Button>,
            ] : undefined
          }
          showReport={!!reportLabels[t.key]}
          reportLabel={reportLabels[t.key]}
        />
      ))}

      <Card
        className="panel-card"
        title={
          <Space>
            <ScheduleOutlined />
            20:00夜间计算任务
          </Space>
        }
      >
        <Paragraph style={{ marginTop: 0 }}>
          这是挂在 API 进程里的<strong>闹钟</strong>（默认 {nightly?.schedule || '20:00'}）：
          到点后自动执行「夜跑流水线」。本任务日志写入{' '}
          <Text code>{'logs/nightly_pipeline/{执行当天}.log'}</Text>（例如 12-16 晚跑记 12-16.log）。影子账按库内最新行情日算策略，
          落盘 <Text code>{'shadow/{下一工作日}.json'}</Text>（仅 JSON 的 trade_date / 文件名跳下一工作日）。次日 8:00 盘前与 9:15 盘中首拍读次日标签影子账。启用/禁用只管会不会每天自动响；
        </Paragraph>
        <div style={{ marginBottom: 12 }}>
          <Text type="secondary" style={{ marginRight: 8 }}>
            当前定时任务状态：
          </Text>
          <Space size={6}>
            {enabledTag(nightly?.enabled)}
            {schedulerExecTag(nightly?.status)}
          </Space>
        </div>
        <Row gutter={[12, 12]}>
          <Col xs={24} md={12}>
            {[
              { k: '上次运行', v: nightly?.last_run || '—' },
              { k: '上次结果', v: nightly?.last_status || '—' },
              { k: '上次信息', v: nightly?.last_message || '—' },
              { k: '下次运行', v: nightly?.next_run || '—' },
            ].map((item) => (
              <div className="kv-row" key={item.k}>
                <Text type="secondary">{item.k}</Text>
                <Text code style={{ maxWidth: '70%', textAlign: 'right' }}>
                  {item.v}
                </Text>
              </div>
            ))}
            <Space wrap style={{ marginTop: 12 }}>
              <Button
                type="primary"
                icon={<PlayCircleOutlined />}
                loading={busy === 'run'}
                disabled={!!busy && busy !== 'run'}
                onClick={() => {
                  // 与 nightly_scheduler._execute → _parse_args([]) 默认一致
                  const syncDays = 15
                  const factorDays = 5
                  const lookback = 120
                  const endDay = dayjs().format('YYYY-MM-DD')
                  const syncStart = dayjs().subtract(syncDays, 'day').format('YYYY-MM-DD')
                  const factorStart = dayjs().subtract(factorDays, 'day').format('YYYY-MM-DD')
                  Modal.confirm({
                    title: '立即跑定时夜跑？',
                    width: 520,
                    content: (
                      <Space orientation="vertical" size={10} style={{ width: '100%', marginTop: 8 }}>
                        <Text>
                          用调度器默认参数立刻执行完整夜跑流水线（不使用下方「手动触发」里的自选区间），可能较久。
                        </Text>
                        <div>
                          <Text strong>时间范围</Text>
                          <div className="kv-row">
                            <Text type="secondary">结束日</Text>
                            <Text code>{endDay}（今天）</Text>
                          </div>
                          <div className="kv-row">
                            <Text type="secondary">行情/资金流同步</Text>
                            <Text code>
                              {syncStart} ~ {endDay}（近 {syncDays} 自然日）
                            </Text>
                          </div>
                          <div className="kv-row">
                            <Text type="secondary">因子预计算</Text>
                            <Text code>
                              {factorStart} ~ {endDay}（近 {factorDays} 自然日）
                            </Text>
                          </div>
                          <div className="kv-row">
                            <Text type="secondary">因子滚动窗口</Text>
                            <Text code>lookback={lookback} 日</Text>
                          </div>
                        </div>
                        <div>
                          <Text strong>将依次执行</Text>
                          <ol style={{ margin: '8px 0 0', paddingLeft: 20 }}>
                            <li>
                              启动 stockdb 本地服务（<Text code>D:\stockdb\stockdb.exe</Text>，确保 7899 端口就绪）
                            </li>
                            <li>
                              日志写入 logs/nightly_pipeline/{endDay}.log（按执行当晚日期，与影子账文件名无关）
                            </li>
                            <li>更新 stockdb 本地行情（数据更新.exe）</li>
                            <li>同步日线 OHLCV（stockdb → PostgreSQL）</li>
                            <li>同步资金流（stockdb → PostgreSQL）</li>
                            <li>预计算因子（板块 / 龙头 / 合力等写入 PostgreSQL）</li>
                            <li>
                              写影子账到 <Text code>{'shadow/{下一工作日}.json'}</Text>
                              （按当晚最新行情日算策略，标签 trade_date 为下一工作日，供次日盘前/早盘读取）
                            </li>
                            <li>最近 10 天全市场日线覆盖率抽查</li>
                          </ol>
                        </div>
                        <Text type="secondary" style={{ fontSize: 12 }}>
                          提交后会出现在下方「执行结果」；本卡「调度日志」跟最新落盘文件。
                        </Text>
                      </Space>
                    ),
                    okText: '开始执行',
                    cancelText: '取消',
                    onOk: () => actNightly('run'),
                  })
                }}
              >
                立即跑
              </Button>
              <Button
                disabled={!!busy}
                loading={busy === 'enable'}
                onClick={() => void actNightly('enable')}
              >
                启用
              </Button>
              <Button
                disabled={!!busy}
                loading={busy === 'disable'}
                onClick={() => void actNightly('disable')}
              >
                禁用
              </Button>
            </Space>
          </Col>
          <Col xs={24} md={12}>
            <Collapse
              size="small"
              items={[
                {
                  key: 'report',
                  label: '最近一份夜跑报告',
                  children: (
                    <pre className="mono job-pre" style={{ maxHeight: 320 }}>
                      {(nightly?.latest_report || '').trim() || '暂无报告'}
                    </pre>
                  ),
                },
                {
                  key: 'logs',
                  label: '调度日志预览（最近 100 行）',
                  children: (
                    <>
                      {nightly?.log_file && (
                        <div style={{ marginBottom: 8 }}>
                          <Text type="secondary">完整日志文件：</Text>
                          <Text code copyable style={{ fontSize: 12 }}>
                            {nightly.log_file}
                          </Text>
                        </div>
                      )}
                      <pre className="mono job-pre" style={{ maxHeight: 320 }}>
                        {(nightly?.logs || []).join('\n') || '暂无日志'}
                      </pre>
                    </>
                  ),
                },
              ]}
            />
          </Col>
        </Row>
      </Card>

      <Card className="panel-card" title="手动触发">
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 12 }}
          title="先选区间，再点按钮；每次提交前会弹出确认。"
          description="同步 / 预计算 / 流水线 / 测评 / 灯色检测都会带上这里的开始与结束日；下方 4 个「（结束时间）」按钮只使用「结束」日期。定时调度的「立即跑」不受此项影响。重任务（同步/夜跑/测评等）最多 2 个同时执行：超过的会显示 queued 排队，拿到并发名额后才变 running。"
        />
        <Space wrap align="end" style={{ marginBottom: 16 }}>
          <Form.Item label="开始" style={{ marginBottom: 0 }}>
            <DatePicker
              value={start ? dayjs(start) : null}
              onChange={(d) => setStart(d ? d.format('YYYY-MM-DD') : '')}
              allowClear={false}
              style={{ width: 150 }}
            />
          </Form.Item>
          <Form.Item label="结束" style={{ marginBottom: 0 }}>
            <DatePicker
              value={end ? dayjs(end) : null}
              onChange={(d) => setEnd(d ? d.format('YYYY-MM-DD') : '')}
              allowClear={false}
              style={{ width: 150 }}
            />
          </Form.Item>
          <Form.Item label="测评宇宙" style={{ marginBottom: 0 }}>
            <Select
              value={universeMode}
              onChange={(v) => setUniverseMode(v)}
              options={UNIVERSE_OPTIONS}
              style={{ width: 140 }}
            />
          </Form.Item>
          <Button
            size="small"
            onClick={() => {
              const r = defaultRange(2)
              setStart(r.start)
              setEnd(r.end)
            }}
          >
            近 2 日
          </Button>
          <Button
            size="small"
            onClick={() => {
              const r = defaultRange(15)
              setStart(r.start)
              setEnd(r.end)
            }}
          >
            近 15 日
          </Button>
          <Button
            size="small"
            onClick={() => {
              const r = defaultRange(30)
              setStart(r.start)
              setEnd(r.end)
            }}
          >
            近 30 日
          </Button>
          <Button
            size="small"
            onClick={() => {
              const y = dayjs().year()
              setStart(`${y}-01-01`)
              setEnd(dayjs().format('YYYY-MM-DD'))
            }}
          >
            今年至今
          </Button>
        </Space>

        <Row gutter={[12, 12]}>
          <Col xs={24} lg={8}>
            <Card size="small" type="inner" title="行情同步" styles={{ body: { paddingTop: 12 } }}>
              <Paragraph type="secondary" style={{ fontSize: 12, marginTop: 0 }}>
                均从 stockdb → PostgreSQL；按上方区间写入，不改调度配置。
              </Paragraph>
              <Space orientation="vertical" style={{ width: '100%' }}>
                <Button block disabled={!!busy} onClick={() => confirmTrigger('ohlcv')}>
                  同步日线
                </Button>
                <Button block disabled={!!busy} onClick={() => confirmTrigger('ohlcv_5m')}>
                  同步 5 分钟
                </Button>
                <Button block disabled={!!busy} onClick={() => confirmTrigger('ohlcv_1m')}>
                  同步 1 分钟
                </Button>
                <Button block disabled={!!busy} onClick={() => confirmTrigger('ohlcv_index')}>
                  同步指数
                </Button>
                <Button block disabled={!!busy} onClick={() => confirmTrigger('capital_flow')}>
                  同步资金流
                </Button>
                <Button block disabled={!!busy} onClick={() => confirmTrigger('lhb')}>
                  同步龙虎榜
                </Button>
                <Button block disabled={!!busy} onClick={() => confirmTrigger('sector')}>
                  同步板块成分
                </Button>
                <Space.Compact style={{ width: '100%' }}>
                  <InputNumber
                    min={2000}
                    max={2100}
                    value={calendarYear}
                    disabled={!!busy}
                    onChange={(value) => setCalendarYear(Number(value) || new Date().getFullYear())}
                    style={{ width: 96 }}
                  />
                  <Button
                    block
                    disabled={!!busy}
                    loading={busy === 'trade_calendar'}
                    onClick={() => {
                      const year = calendarYear
                      Modal.confirm({
                        title: `确认同步 ${year} 年交易日历`,
                        content: '一次同步一年，写入 trade_calendar。优先 stockdb，在线不可用时改用备用交易日历。',
                        okText: '开始同步',
                        cancelText: '取消',
                        onOk: async () => {
                          setBusy('trade_calendar')
                          try {
                            const res = await api.triggerData('trade_calendar', { year })
                            message.success(`已提交 ${year} 年交易日历同步 · job ${res.job_id}`)
                            setResultTab('jobs')
                            await refresh()
                          } catch (e) {
                            setError(e instanceof Error ? e.message : String(e))
                            throw e
                          } finally {
                            setBusy('')
                          }
                        },
                      })
                    }}
                  >
                    同步交易日历
                  </Button>
                </Space.Compact>
                {calendarYears ? (
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    已同步：{calendarYears}
                  </Text>
                ) : null}
              </Space>
            </Card>
          </Col>

          <Col xs={24} lg={8}>
            <Card size="small" type="inner" title="因子 / 流水线（手动）" styles={{ body: { paddingTop: 12 } }}>
              <Paragraph type="secondary" style={{ fontSize: 12, marginTop: 0 }}>
                和上面定时器跑的是<strong>同一套流水线</strong>，区别只是：这里按你选的区间立刻提交异步任务；
              </Paragraph>
              <Space orientation="vertical" style={{ width: '100%' }}>
                <Button block disabled={!!busy} onClick={() => confirmTrigger('precompute')}>
                  区间预计算因子
                </Button>
                <Button
                  block
                  type="primary"
                  disabled={!!busy}
                  onClick={() => confirmTrigger('nightly')}
                >
                  区间夜间计算任务（无预计算）
                </Button>

                <Button block disabled={!!busy} onClick={() => confirmTrigger('task_premarket')}>
                  8:00盘前体检任务（结束时间）
                </Button>
                <Button block disabled={!!busy} onClick={() => confirmTrigger('task_intraday')}>
                  9:15到14:55盘中任务（结束时间）
                </Button>
                <Button block disabled={!!busy} onClick={() => confirmTrigger('task_postmarket')}>
                  18:00盘后复盘任务（结束时间）
                </Button>
                <Button block disabled={!!busy} onClick={() => confirmTrigger('task_nightly')}>
                  20:00夜间计算任务（结束时间）
                </Button>
              </Space>
            </Card>
          </Col>

          <Col xs={24} lg={8}>
            <Card size="small" type="inner" title="研究脚本" styles={{ body: { paddingTop: 12 } }}>
              <Paragraph type="secondary" style={{ fontSize: 12, marginTop: 0 }}>
                测评走上方区间与宇宙；单因子请到 研究 → 因子库 行内「测评」。
              </Paragraph>
              <Space orientation="vertical" style={{ width: '100%' }}>
                <Button block disabled={!!busy} onClick={() => confirmTrigger('factor_eval')}>
                  因子测评（当前区间）
                </Button>
                <Button
                  block
                  disabled={!!busy}
                  onClick={() => confirmTrigger('overnight_backtest')}
                >
                  隔夜回测（跳过网格）
                </Button>
                <Button block disabled={!!busy} onClick={() => confirmTrigger('light_detector')}>
                  市场灯色检测
                </Button>
                <Button block disabled={!!busy} onClick={() => confirmTrigger('volatility_detector')}>
                  市场波动检测
                </Button>
                <Button block danger disabled={!!busy} onClick={() => setQuoteOpen(true)}>
                  手动报价
                </Button>
                {lastQuote?.order_id && (
                  <Text
                    type={lastQuote.order_status === 'rejected' ? 'danger' : 'secondary'}
                    style={{ fontSize: 12, wordBreak: 'break-all' }}
                  >
                    上次手动报价：{lastQuote.order_id} · xt_order_id=
                    {String(lastQuote.xt_order_id ?? '—')} · 状态 {lastQuote.order_status || '—'}
                    {lastQuote.rejection_reason ? ` · ${lastQuote.rejection_reason}` : ''}
                  </Text>
                )}
              </Space>
            </Card>
          </Col>
        </Row>
      </Card>

      <Card
        className="panel-card"
        title="执行结果"
        extra={
          <Button size="small" disabled={!!busy} onClick={() => void refresh()}>
            刷新结果
          </Button>
        }
      >
        <Tabs
          activeKey={resultTab}
          onChange={setResultTab}
          items={[
            {
              key: 'jobs',
              label: `异步任务 (${hasJobFilter ? `${filteredJobs.length}/${jobs.length}` : jobs.length})`,
              children: (
                <>
                  <Paragraph type="secondary" style={{ marginTop: 0 }}>
                    手动触发、定时触发与策略回测都会出现在这里；有测评 / 回测产物时可直接点开。
                  </Paragraph>
                  <Space wrap size={8} style={{ marginBottom: 12 }}>
                    <Checkbox
                      checked={hideIntraday}
                      onChange={(e) => setHideIntraday(e.target.checked)}
                    >
                      屏蔽盘中任务
                    </Checkbox>
                    <Select
                      allowClear
                      placeholder="任务类型筛选"
                      value={jobKindFilter}
                      onChange={(v) => setJobKindFilter(v ?? null)}
                      options={jobKindOptions}
                      style={{ width: 220 }}
                    />
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      显示 {filteredJobs.length} / {jobs.length} 条
                    </Text>
                    {hasJobFilter && (
                      <Button
                        type="link"
                        size="small"
                        style={{ padding: 0 }}
                        onClick={() => {
                          setHideIntraday(false)
                          setJobKindFilter(null)
                        }}
                      >
                        清除筛选
                      </Button>
                    )}
                  </Space>
                  <Table
                    rowKey="id"
                    size="small"
                    columns={jobColumns}
                    dataSource={filteredJobs}
                    pagination={{ pageSize: 10, hideOnSinglePage: true }}
                    locale={{
                      emptyText: hasJobFilter ? '当前筛选条件下没有任务' : '暂无异步任务',
                    }}
                  />
                </>
              ),
            },
            {
              key: 'evals',
              label: `因子测评 (${evals.length})`,
              children: (
                <>
                  <Paragraph type="secondary" style={{ marginTop: 0 }}>
                    任务一开始就会占位；进行中约 2.5s 刷新进度，完成后可看 IC 明细。
                  </Paragraph>
                  <Table
                    rowKey="id"
                    size="small"
                    columns={evalColumns}
                    dataSource={evals}
                    pagination={{ pageSize: 10, hideOnSinglePage: true }}
                    locale={{ emptyText: '暂无测评结果。可在本页提交，或到因子库行内测评。' }}
                  />
                </>
              ),
            },
          ]}
        />
      </Card>

      <Drawer
        title={
          evalDetail ? (
            <Space>
              <Text strong>
                {evalDetail.layer}.{evalDetail.field}
              </Text>
              <Text type="secondary" code style={{ fontSize: 12 }}>
                {evalDetail.id}
              </Text>
            </Space>
          ) : (
            '测评明细'
          )
        }
        open={!!evalDetail}
        onClose={() => setEvalDetail(null)}
        size={720}
      >
        {evalDetail && (
          <>
            <Paragraph type="secondary">
              {evalDetail.start} ~ {evalDetail.end} · {evalDetail.universe_mode} · period=
              {evalDetail.period}
            </Paragraph>
            <Divider style={{ margin: '12px 0' }} />
            <Table
              size="small"
              rowKey={(row) => `${row.layer}-${row.field}-${row.Grade ?? ''}`}
              columns={detailColumns}
              dataSource={(evalDetail.rows || []).slice(0, 50)}
              pagination={false}
            />
          </>
        )}
      </Drawer>

      <Drawer
        title={
          jobDetail ? (
            <Space>
              <Text strong>{kindLabel(jobDetail.kind)}</Text>
              <Tag color={jobTagColor(jobDetail.status)}>{jobStatusLabel(jobDetail.status)}</Tag>
            </Space>
          ) : (
            '任务详情'
          )
        }
        open={!!jobDetail}
        onClose={() => setJobDetail(null)}
        size={720}
      >
        {jobDetail && (
          <>
            <div className="kv-row">
              <Text type="secondary">job id</Text>
              <Text code>{jobDetail.id}</Text>
            </div>
            <div className="kv-row">
              <Text type="secondary">时间范围</Text>
              <Text code>
                {(() => {
                  const p = asRecord(jobDetail.params)
                  if (typeof p.start === 'string' && typeof p.end === 'string' && p.start && p.end) {
                    return `${p.start} ~ ${p.end}`
                  }
                  const fromLog = (jobDetail.logs || []).find((ln) =>
                    /\d{4}-\d{2}-\d{2}~\d{4}-\d{2}-\d{2}/.test(ln),
                  )
                  const m = fromLog?.match(/(\d{4}-\d{2}-\d{2})~(\d{4}-\d{2}-\d{2})/)
                  if (m) return `${m[1]} ~ ${m[2]}`
                  return '—'
                })()}
              </Text>
            </div>
            <div className="kv-row">
              <Text type="secondary">说明</Text>
              <Text>{jobDetail.message || '—'}</Text>
            </div>
            {jobDetail.abort_requested &&
              (jobDetail.status === 'queued' || jobDetail.status === 'running') && (
                <Alert
                  type="warning"
                  showIcon
                  style={{ margin: '8px 0' }}
                  title="终止中"
                  description="已请求终止，等待当前批次结束后停止（非强杀）。"
                />
              )}
            {jobDetail.status === 'queued' && (
              <Alert
                type="info"
                showIcon
                style={{ margin: '8px 0' }}
                title="排队中"
                description="已有 2 个隔离任务在执行，等待并发名额释放后再运行。"
              />
            )}
            <div className="kv-row">
              <Text type="secondary">创建 / 完成</Text>
              <Text code>
                {formatDateTime(jobDetail.created_at) || '—'} /{' '}
                {formatDateTime(jobDetail.finished_at) || '—'}
              </Text>
            </div>
            {typeof jobResult.eval_id === 'string' && (
              <div className="kv-row">
                <Text type="secondary">测评</Text>
                <Button
                  type="link"
                  style={{ padding: 0 }}
                  onClick={() => {
                    const id = String(jobResult.eval_id)
                    setJobDetail(null)
                    void openEval(id)
                  }}
                >
                  {jobResult.eval_id}
                </Button>
              </div>
            )}
            {typeof jobResult.backtest_id === 'string' && (
              <div className="kv-row">
                <Text type="secondary">回测</Text>
                <Link to={`/research/backtests/${jobResult.backtest_id}`}>
                  {jobResult.backtest_id}
                </Link>
              </div>
            )}

            {lightRunId && (
              <>
                <Divider style={{ margin: '12px 0' }} />
                <Text strong>市场灯色检测结果</Text>
                {!jobResult.run_id && lightFallback?.run_id && (
                  <Alert
                    type="info"
                    showIcon
                    style={{ margin: '8px 0' }}
                    title="该任务未回传产物路径，已加载磁盘上最近一次灯色检测结果。"
                  />
                )}
                <div className="kv-row">
                  <Text type="secondary">区间</Text>
                  <Text code>
                    {String(lightMerged.start || '—')} ~ {String(lightMerged.end || '—')}
                  </Text>
                </div>
                <div className="kv-row">
                  <Text type="secondary">统计</Text>
                  <Text>
                    绿灯 {Number(lightCounts.green) || 0} · 黄灯{' '}
                    {Number(lightCounts.yellow) || 0} · 红灯 {Number(lightCounts.red) || 0}（共{' '}
                    {Number(lightMerged.total_days) || 0} 天）
                  </Text>
                </div>
                {typeof lightLatest.grade === 'string' && (
                  <div className="kv-row">
                    <Text type="secondary">末日灯色</Text>
                    <Text>
                      {String(lightLatest.trade_date || '')} ·{' '}
                      <Tag color={gradeTagColor(String(lightLatest.grade))} style={{ marginLeft: 4 }}>
                        {gradeLabel(String(lightLatest.grade))}
                      </Tag>
                    </Text>
                  </div>
                )}
                <Space wrap style={{ margin: '8px 0 12px' }}>
                  <Button href={lightArtifactUrl(lightRunId, 'light_detection.csv')} target="_blank">
                    下载 CSV
                  </Button>
                  {Boolean(lightMerged.plot_name) && (
                    <Button
                      type="primary"
                      href={lightArtifactUrl(lightRunId, 'light_detection.png')}
                      target="_blank"
                    >
                      打开图表
                    </Button>
                  )}
                </Space>
                {Boolean(lightMerged.plot_name) && (
                  <img
                    src={lightArtifactUrl(lightRunId, 'light_detection.png')}
                    alt="light detection"
                    style={{
                      width: '100%',
                      borderRadius: 8,
                      border: '1px solid #eef2f7',
                      background: '#fff',
                    }}
                  />
                )}
                {lightPreview.length > 0 && (
                  <Table
                    size="small"
                    style={{ marginTop: 12 }}
                    rowKey={(row) => String(row.trade_date)}
                    pagination={false}
                    dataSource={lightPreview}
                    columns={[
                      { title: '日期', dataIndex: 'trade_date', width: 120 },
                      {
                        title: '灯色',
                        dataIndex: 'grade',
                        render: (v: string) => (
                          <Tag color={gradeTagColor(String(v || ''))}>{gradeLabel(String(v || ''))}</Tag>
                        ),
                      },
                      {
                        title: 'trend_gap',
                        dataIndex: 'trend_gap',
                        render: (v) => <Text code>{fmtCell(v)}</Text>,
                      },
                      {
                        title: 'score',
                        dataIndex: 'score',
                        render: (v) => <Text code>{fmtCell(v)}</Text>,
                      },
                    ]}
                  />
                )}
              </>
            )}

            {volRunId && (
              <>
                <Divider style={{ margin: '12px 0' }} />
                <Text strong>市场波动检测结果</Text>
                {!jobResult.run_id && volFallback?.run_id && (
                  <Alert
                    type="info"
                    showIcon
                    style={{ margin: '8px 0' }}
                    title="该任务未回传产物路径，已加载磁盘上最近一次市场波动检测结果。"
                  />
                )}
                <div className="kv-row">
                  <Text type="secondary">区间</Text>
                  <Text code>
                    {String(volMerged.start || '—')} ~ {String(volMerged.end || '—')}
                  </Text>
                </div>
                <div className="kv-row">
                  <Text type="secondary">统计</Text>
                  <Text>
                    低波 {Number(volCounts.low) || 0} · 常态 {Number(volCounts.normal) || 0} · 高波{' '}
                    {Number(volCounts.high) || 0}（共 {Number(volMerged.total_days) || 0} 天）
                  </Text>
                </div>
                {typeof volLatest.volatility_regime === 'string' && (
                  <div className="kv-row">
                    <Text type="secondary">末日档位</Text>
                    <Text>
                      {String(volLatest.trade_date || '')} ·{' '}
                      <Tag style={{ marginLeft: 4 }}>
                        {volatilityRegimeLabel(String(volLatest.volatility_regime))}
                      </Tag>
                    </Text>
                  </div>
                )}
                <Space wrap style={{ margin: '8px 0 12px' }}>
                  <Button href={volatilityArtifactUrl(volRunId, 'volatility_detection.csv')} target="_blank">
                    下载 CSV
                  </Button>
                  {Boolean(volMerged.plot_name) && (
                    <Button
                      type="primary"
                      href={volatilityArtifactUrl(volRunId, 'volatility_detection.png')}
                      target="_blank"
                    >
                      打开图表
                    </Button>
                  )}
                </Space>
                {Boolean(volMerged.plot_name) && (
                  <img
                    src={volatilityArtifactUrl(volRunId, 'volatility_detection.png')}
                    alt="volatility detection"
                    style={{
                      width: '100%',
                      borderRadius: 8,
                      border: '1px solid #eef2f7',
                      background: '#fff',
                    }}
                  />
                )}
                {volPreview.length > 0 && (
                  <Table
                    size="small"
                    style={{ marginTop: 12 }}
                    rowKey={(row) => String(row.trade_date)}
                    pagination={false}
                    dataSource={volPreview}
                    columns={[
                      { title: '日期', dataIndex: 'trade_date', width: 120 },
                      {
                        title: '档位',
                        dataIndex: 'volatility_regime',
                        render: (v: string) => <Tag>{volatilityRegimeLabel(String(v || ''))}</Tag>,
                      },
                      {
                        title: 'risk_scale',
                        dataIndex: 'risk_scale',
                        render: (v) => <Text code>{fmtCell(v)}</Text>,
                      },
                    ]}
                  />
                )}
              </>
            )}

            <Divider style={{ margin: '12px 0' }} />
            {jobLogFileOf(jobDetail) && (
              <div style={{ marginBottom: 8 }}>
                <Text type="secondary">完整日志文件：</Text>
                <Text code copyable style={{ fontSize: 12 }}>
                  {jobLogFileOf(jobDetail)}
                </Text>
              </div>
            )}
            <Text type="secondary">
              日志{jobDetail.logs?.length ? `（最近 ${Math.min(120, jobDetail.logs.length)} 条，共 ${jobDetail.logs.length} 条）` : ''}
            </Text>
            <pre className="mono job-pre" style={{ marginTop: 8 }}>
              {(jobDetail.logs || []).slice(-120).join('\n') || '暂无日志'}
            </pre>
          </>
        )}
      </Drawer>

      <Modal
        open={quoteOpen}
        title="手动报价（直接 QMT 下单）"
        width={520}
        okText="确认下单"
        cancelText="取消"
        confirmLoading={quoteSubmitting}
        okButtonProps={{ danger: true }}
        onCancel={() => {
          if (!quoteSubmitting) {
            setQuoteOpen(false)
            quoteForm.resetFields()
          }
        }}
        onOk={() => void submitManualQuote()}
      >
        <Space orientation="vertical" size={10} style={{ width: '100%', marginTop: 4 }}>
          <Text type="danger" strong>
            直接经 QMT 桥提交真实限价委托（会占用/冻结资金并成交），请核对代码、方向、价格、份数。
          </Text>
          <Form
            form={quoteForm}
            layout="vertical"
            initialValues={{ direction: 'buy' }}
            style={{ width: '100%' }}
          >
            <Form.Item
              name="code"
              label="标的"
              rules={[
                { required: true, message: '请填写标的代码' },
                {
                  pattern: /^(SH|SZ|BJ)?\d{6}(\.(SH|SZ|BJ))?$/i,
                  message: '6 位代码，如 511090 或 511090.SH',
                },
              ]}
            >
              <Input placeholder="如 511090 或 511090.SH" allowClear />
            </Form.Item>
            <Form.Item name="direction" label="方向" rules={[{ required: true }]}>
              <Radio.Group
                optionType="button"
                buttonStyle="solid"
                options={[
                  { label: '买入', value: 'buy' },
                  { label: '卖出', value: 'sell' },
                ]}
              />
            </Form.Item>
            <Form.Item
              name="price"
              label="价格（限价）"
              rules={[{ required: true, message: '请填写价格' }]}
            >
              <InputNumber
                min={0.001}
                max={100000}
                step={0.001}
                precision={3}
                style={{ width: '100%' }}
                placeholder="如 124.312"
              />
            </Form.Item>
            <Form.Item
              name="volume"
              label="份数（100 的整数倍）"
              rules={[
                { required: true, message: '请填写份数' },
                {
                  validator: (_rule, value) => {
                    const n = Number(value)
                    if (!Number.isFinite(n) || !Number.isInteger(n) || n <= 0) {
                      return Promise.reject(new Error('份数须为正整数'))
                    }
                    if (n % 100 !== 0) {
                      return Promise.reject(new Error('份数须为 100 的整数倍（按手委托）'))
                    }
                    return Promise.resolve()
                  },
                },
              ]}
            >
              <InputNumber min={1} step={100} precision={0} style={{ width: '100%' }} placeholder="如 2900" />
            </Form.Item>
          </Form>
          <Text type="secondary" style={{ fontSize: 12 }}>
            份数须为 100 的整数倍（QMT 按手受理，1 股等非整手委托会被 QMT 直接丢弃、不进柜台）。
            卖出前请确认该标的可用持仓足够；实际报出前仍走限价风控：价格裁剪到涨跌停区间，跌停不买、涨停不卖；
            行情非当天或无有效涨跌停价会拒单。订单号以 MANUAL- 开头，可在订单列表查看，同时记入「异步任务」的「手动报价·QMT下单」。
          </Text>
        </Space>
      </Modal>
    </div>
  )
}
