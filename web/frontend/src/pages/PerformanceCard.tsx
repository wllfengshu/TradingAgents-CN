import { useEffect, useMemo, useState } from 'react'
import { Alert, Button, Card, Col, Empty, Row, Segmented, Space, Statistic, Tooltip, Typography } from 'antd'
import { QuestionCircleOutlined, ReloadOutlined } from '@ant-design/icons'
import {
  Area,
  AreaChart,
  CartesianGrid,
  Line,
  LineChart,
  ReferenceArea,
  ReferenceLine,
  ResponsiveContainer,
  Tooltip as ChartTooltip,
  XAxis,
  YAxis,
} from 'recharts'
import { api, type PerformanceChartPoint, type PerformanceResult } from '../api'

const { Text } = Typography

// 涨红跌绿（A 股习惯）：收益为正用红，回撤/亏损用绿；实盘对照点用橙色区分。
const UP = '#dc2626'
const DOWN = '#16a34a'
const ACTUAL = '#f59e0b'

const RANGES = [
  { label: '近1月', value: '1m' },
  { label: '近3月', value: '3m' },
  { label: '近6月', value: '6m' },
  { label: '近1年', value: '1y' },
  { label: '全部', value: 'all' },
]

function pctText(value: unknown, digits = 2): string {
  const n = Number(value)
  if (value == null || value === '' || !Number.isFinite(n)) return '—'
  return `${n > 0 ? '+' : ''}${n.toFixed(digits)}%`
}

function fmtMoney(value: unknown): string {
  const n = Number(value)
  if (value == null || !Number.isFinite(n)) return '—'
  return `¥${n.toLocaleString('zh-CN', { maximumFractionDigits: 2 })}`
}

const TOOLTIP_STYLE = {
  background: '#fff',
  border: '1px solid #e2e8f0',
  borderRadius: 12,
  boxShadow: '0 1px 3px rgba(0,0,0,0.05)',
  fontSize: 12,
}

type Props = { variant?: 'actual' | 'shadow' }

/** 把连续自然日轴上同类型的日期合并成背景带（休市日 / 交易日行情未就绪）。 */
function collectBands(
  series: PerformanceChartPoint[],
  type: 'closed' | 'pending',
): { from: string; to: string }[] {
  const bands: { from: string; to: string }[] = []
  let cur: { from: string; to: string } | null = null
  for (const p of series) {
    if (p.day_type === type) {
      if (cur) cur.to = p.date
      else cur = { from: p.date, to: p.date }
    } else if (cur) {
      bands.push(cur)
      cur = null
    }
  }
  if (cur) bands.push(cur)
  return bands
}

/** 收益曲线 + 最大回撤。actual 按实际成交订单，shadow 按影子账目标持仓；共用图表与指标。 */
export default function PerformanceCard({ variant = 'actual' }: Props) {
  const isShadow = variant === 'shadow'
  const curveName = isShadow ? '影子账组合累计收益率' : '成交账户累计收益率'
  const [range, setRange] = useState('1y')
  const [doc, setDoc] = useState<PerformanceResult | null>(null)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(false)
  const [tick, setTick] = useState(0)

  useEffect(() => {
    let alive = true
    const load = async () => {
      setLoading(true)
      try {
        const d = isShadow
          ? await api.getShadowPerformance(range)
          : await api.getPerformance(range)
        if (!alive) return
        setDoc(d)
        setError('')
      } catch (e) {
        if (!alive) return
        setError(e instanceof Error ? e.message : String(e))
      } finally {
        if (alive) setLoading(false)
      }
    }
    void load()
    return () => {
      alive = false
    }
  }, [range, tick, isShadow])

  const m = doc?.metrics || {}
  const series = useMemo(() => {
    const rows: PerformanceChartPoint[] = doc?.chart_series ?? doc?.series ?? []
    return rows.map((p) => ({
      ...p,
      // 兼容旧后端：无 day_type 时按 is_trading 回退，旧后端无 chart_series 时全是交易日
      day_type: p.day_type ?? (p.is_trading === false ? 'closed' : 'trading'),
      // 橙点以 chart_series 为准：休市/待就绪日补点也有 actual_nav，指标计数与图上橙点严格一致
      actual_return_pct: p.actual_nav == null ? null : (p.actual_nav - 1) * 100,
    }))
  }, [doc])
  // 连续段背景带：灰色=休市日（周末/节假日），浅黄=交易日但当日行情尚未入库（如盘中/夜跑前）。
  // 两者都不能仅凭「有没有净值行」判断，否则今日等未同步日线的工作日会被误标成休市。
  const offBands = useMemo(() => collectBands(series, 'closed'), [series])
  const pendingBands = useMemo(() => collectBands(series, 'pending'), [series])
  const closedDaySet = useMemo(
    () => new Set(series.filter((p) => p.day_type === 'closed').map((p) => p.date)),
    [series],
  )
  const pendingDaySet = useMemo(
    () => new Set(series.filter((p) => p.day_type === 'pending').map((p) => p.date)),
    [series],
  )
  // 显式给出 X 轴刻度：短区间（≤10 天）全部显示，保证周末/休市日（如 12-20）
  // 也出现在轴上；长区间均匀抽样约 8 个刻度，避免标签重叠。
  const xTicks = useMemo(() => {
    const dates = series.map((p) => p.date)
    if (dates.length <= 10) return dates
    const maxTicks = 8
    const step = Math.ceil((dates.length - 1) / (maxTicks - 1))
    const out: string[] = []
    for (let i = 0; i < dates.length; i += step) out.push(dates[i])
    if (out[out.length - 1] !== dates[dates.length - 1]) out.push(dates[dates.length - 1])
    return out
  }, [series])
  const dayLabel = (v: unknown) => {
    const s = String(v)
    if (closedDaySet.has(s)) return `${s}（休市）`
    if (pendingDaySet.has(s)) return `${s}（交易日·行情未就绪）`
    return s
  }
  const totalColor = Number(m.total_return_pct ?? 0) >= 0 ? UP : DOWN
  // 两条线是否真的有可画的数据，都以图表行 chart_series 为准（与画出来的线严格一致）：
  // 红线=return_pct；橙线=actual_return_pct（由 actual_nav 归一化而来）。
  const hasCurve = series.some((p) => p.return_pct != null)
  const hasActual = series.some((p) => p.actual_return_pct != null)
  // 实盘资产基准日：load_actual_points 以区间内首个 18:00 记录为 1.0，通常晚于红线基准日。
  const actualBaseDate = doc?.actual_base_date ?? m.actual_base_date ?? null

  return (
    <Card
      className="panel-card"
      loading={loading && !doc}
      title={
        <Space size={8} wrap>
          <span>收益率曲线 / 最大回撤</span>
        </Space>
      }
      extra={
        <Space size={8} wrap>
          <Segmented value={range} onChange={(v) => setRange(String(v))} options={RANGES} />
          <Text type="secondary" style={{ fontSize: 12 }}>
            {loading ? '加载中…' : `生效区间 ${m.start || '—'} ~ ${m.end || '—'}`}
          </Text>
          <Button size="small" icon={<ReloadOutlined />} loading={loading} onClick={() => setTick((n) => n + 1)}>
            刷新
          </Button>
        </Space>
      }
    >
      {error && <Alert type="error" showIcon title={`收益曲线加载失败：${error}`} style={{ marginBottom: 12 }} />}
      {doc && !doc.available && !error && (
        <Alert type="info" showIcon title={doc.error || '暂无曲线数据'} style={{ marginBottom: 12 }} />
      )}
      {doc?.range_clipped && doc?.available && (
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 12 }}
          title={`所选区间被${isShadow ? '首个影子账快照日' : '首笔成交日'}截断：目前只有 ${doc.shadow_start} 起的 ${m.trading_days ?? 0} 个交易日数据`}
          description={`切换更长的快捷区间会返回同一段曲线；随${isShadow ? '影子账快照' : '实际成交订单'}与 18:00 对账积累，各区间会自然区分开。`}
        />
      )}

      <Row gutter={[12, 12]} style={{ marginBottom: 12 }}>
        <Col xs={12} md={8} lg={4}>
          <Card className="stat-card" size="small">
            <Statistic
              title="累计收益率"
              value={pctText(m.total_return_pct)}
              valueStyle={{ color: totalColor, fontSize: 20 }}
            />
          </Card>
        </Col>
        <Col xs={12} md={8} lg={4}>
          <Card className="stat-card" size="small">
            <Statistic
              title={
                <Tooltip title={m.max_drawdown_date ? `最低点 ${m.max_drawdown_date} · 连续 ${m.max_drawdown_duration ?? 0} 个交易日水下` : '区间内净值从历史高点的最大跌幅'}>
                  最大回撤
                </Tooltip>
              }
              value={pctText(m.max_drawdown_pct)}
              valueStyle={{ color: DOWN, fontSize: 20 }}
            />
          </Card>
        </Col>
        <Col xs={12} md={8} lg={4}>
          <Card className="stat-card" size="small">
            <Statistic
              title={<Tooltip title="交易日不足 20 天不显示年化，避免短样本被 252/天数 放大失真">年化收益</Tooltip>}
              value={pctText(m.annualized_return_pct)}
              valueStyle={{ fontSize: 20 }}
            />
          </Card>
        </Col>
        <Col xs={12} md={8} lg={4}>
          <Card className="stat-card" size="small">
            <Statistic title="交易日数" value={m.trading_days ?? 0} suffix="天" valueStyle={{ fontSize: 20 }} />
          </Card>
        </Col>
        <Col xs={12} md={8} lg={4}>
          <Card className="stat-card" size="small">
            <Statistic
              title="实盘总资产"
              value={fmtMoney(m.actual_latest_value)}
              valueStyle={{ fontSize: 18 }}
            />
          </Card>
        </Col>
        <Col xs={12} md={8} lg={4}>
          <Card className="stat-card" size="small">
            <Statistic
              title={
                <Space size={4}>
                  实盘对照点
                  <Tooltip title="18:00 盘后复盘把实盘账户总资产（QMT get_account_info().total_value）记进 daily_reconciliation，一天一条。这里统计所选区间内的记录条数，与图上橙色点一一对应（休市日记录也照样成点）；归一化到区间首个点，未扣除出入金，不是策略收益率。">
                    <QuestionCircleOutlined style={{ color: '#94a3b8', fontSize: 12 }} />
                  </Tooltip>
                </Space>
              }
              value={(m.actual_points ?? 0) as number}
              suffix="个"
              valueStyle={{ fontSize: 20 }}
            />
          </Card>
        </Col>
      </Row>

      {!series.length || !hasCurve ? (
        <Empty
          image={Empty.PRESENTED_IMAGE_SIMPLE}
          description={doc?.error && doc.error !== '所选区间暂无行情数据' ? doc.error : '所选区间暂无净值数据'}
        />
      ) : (
        <Row gutter={[12, 12]}>
          <Col xs={24} lg={12}>
            <Text strong>累计收益率曲线</Text>
            {!hasActual && (
              <Text type="secondary" style={{ fontSize: 12, marginLeft: 8 }}>
                区间内暂无实盘对照点（18:00 对账未入库或未取到总资产），仅显示{isShadow ? '影子账' : '成交账户'}曲线
              </Text>
            )}
            <div className="chart-wrap" style={{ height: 280 }}>
              <ResponsiveContainer width="100%" height="100%">
                <LineChart data={series} margin={{ top: 12, right: 12, left: 0, bottom: 0 }}>
                  <CartesianGrid stroke="#e2e8f0" strokeDasharray="3 3" vertical={false} />
                  {pendingBands.map((b) => (
                    <ReferenceArea key={`pending-${b.from}`} x1={b.from} x2={b.to} fill="#fef3c7" fillOpacity={0.75} strokeOpacity={0} />
                  ))}
                  {offBands.map((b) => (
                    <ReferenceArea key={b.from} x1={b.from} x2={b.to} fill="#f1f5f9" fillOpacity={0.7} strokeOpacity={0} />
                  ))}
                  <XAxis
                    dataKey="date"
                    ticks={xTicks}
                    interval={0}
                    tickFormatter={(v) => String(v).slice(5)}
                    tick={{ fill: '#64748b', fontSize: 11 }}
                    axisLine={false}
                    tickLine={false}
                  />
                  <YAxis
                    tickFormatter={(v) => `${Number(v).toFixed(1)}%`}
                    tick={{ fill: '#64748b', fontSize: 11 }}
                    width={52}
                    domain={['auto', 'auto']}
                    axisLine={false}
                    tickLine={false}
                  />
                  <ChartTooltip
                    contentStyle={TOOLTIP_STYLE}
                    labelFormatter={dayLabel}
                    formatter={(value, name) => [
                      pctText(value),
                      // recharts 的 name 是 Line 的 name 属性（不是 dataKey），
                      // 主曲线 name 由 curveName 传入，不能再按 'return_pct' 判断，
                      // 否则两条线都会落到「实盘资产（归一化）」。
                      name === curveName ? curveName : '实盘资产（归一化）',
                    ]}
                  />
                  <ReferenceLine y={0} stroke="#94a3b8" strokeDasharray="3 3" />
                  <Line
                    type="monotone"
                    dataKey="return_pct"
                    name={curveName}
                    stroke={UP}
                    strokeWidth={2.25}
                    dot={false}
                    activeDot={{ r: 4 }}
                    // 不连空值：交易日但当日行情未入库（pending，如 18:00 盘后任务跑完前的当天）
                    // 后端返回 null，红线必须止于最后一个有行情的交易日，不能跨过空洞把
                    // 前一交易日的值画成今天的数据。休市日由后端沿用前值（carried），曲线仍连续。
                    // 关闭入场动画：Recharts 3 在区间切换/刷新时偶发动画未完成导致某条线不绘制。
                    isAnimationActive={false}
                  />
                  {hasActual && (
                    <Line
                      type="linear"
                      dataKey="actual_return_pct"
                      name="实盘资产（归一化）"
                      stroke={ACTUAL}
                      strokeWidth={1.5}
                      // 连续自然日轴上：休市日沿用前一交易日实盘值（后端 actual_carried=True），
                      // 交易日但无对账记录日为 null；连起来避免橙线被周末切断。
                      // 橙点只在真实记录点画，指标「实盘对照点」数量与图上橙点仍一一对应。
                      connectNulls
                      dot={(props: any) => {
                        if (props?.payload?.actual_carried || props?.cx == null || props?.cy == null) {
                          return <g key={`actual-dot-${props?.payload?.date ?? ''}`} />
                        }
                        return (
                          <circle
                            key={`actual-dot-${props?.payload?.date ?? ''}`}
                            cx={props.cx}
                            cy={props.cy}
                            r={4}
                            fill={ACTUAL}
                            strokeWidth={0}
                          />
                        )
                      }}
                      activeDot={{ r: 5 }}
                      isAnimationActive={false}
                    />
                  )}
                </LineChart>
              </ResponsiveContainer>
            </div>
          </Col>
          <Col xs={24} lg={12}>
            <Text strong>回撤曲线</Text>
            <div className="chart-wrap" style={{ height: 280 }}>
              <ResponsiveContainer width="100%" height="100%">
                <AreaChart data={series} margin={{ top: 12, right: 12, left: 0, bottom: 0 }}>
                  <CartesianGrid stroke="#e2e8f0" strokeDasharray="3 3" vertical={false} />
                  {pendingBands.map((b) => (
                    <ReferenceArea key={`pending-${b.from}`} x1={b.from} x2={b.to} fill="#fef3c7" fillOpacity={0.75} strokeOpacity={0} />
                  ))}
                  {offBands.map((b) => (
                    <ReferenceArea key={b.from} x1={b.from} x2={b.to} fill="#f1f5f9" fillOpacity={0.7} strokeOpacity={0} />
                  ))}
                  <XAxis
                    dataKey="date"
                    ticks={xTicks}
                    interval={0}
                    tickFormatter={(v) => String(v).slice(5)}
                    tick={{ fill: '#64748b', fontSize: 11 }}
                    axisLine={false}
                    tickLine={false}
                  />
                  <YAxis
                    tickFormatter={(v) => `${Number(v).toFixed(1)}%`}
                    tick={{ fill: '#64748b', fontSize: 11 }}
                    width={52}
                    domain={['auto', 0]}
                    axisLine={false}
                    tickLine={false}
                  />
                  <ChartTooltip
                    contentStyle={TOOLTIP_STYLE}
                    labelFormatter={dayLabel}
                    formatter={(value) => [pctText(value), '回撤']}
                  />
                  <ReferenceLine y={0} stroke="#94a3b8" />
                  <Area
                    type="monotone"
                    dataKey="drawdown"
                    name="回撤"
                    stroke={DOWN}
                    fill={DOWN}
                    fillOpacity={0.18}
                    strokeWidth={1.75}
                    dot={false}
                    isAnimationActive={false}
                  />
                </AreaChart>
              </ResponsiveContainer>
            </div>
          </Col>
        </Row>
      )}

      <div style={{ marginTop: 12 }}>
        <Text type="secondary" style={{ fontSize: 12 }}>
          {doc?.source || (isShadow
            ? '影子账目标组合：按每日目标权重 × 个股当日涨跌幅累乘（权重不足 1 视为现金）'
            : '实际成交订单：按成交价成本法重建账户净值（现金+持仓×收盘价）')}
          ；生效区间 {m.start || '—'} ~ {m.end || '—'}，{isShadow ? '快照' : '成交'} {doc?.snapshot_count ?? 0} {isShadow ? '份' : '笔'}。
          {doc?.actual_note ? ` ${doc.actual_note}。` : ''}
          {' '}X 轴按自然日连续展开，灰色带为休市日（净值沿用前一交易日，水平段）、浅黄带为交易日但当日行情尚未入库（如盘中或 18:00 盘后任务跑完前），该日不沿用前值、无净值数据；数据在每个交易日 18:00 盘后任务后更新。实盘对照点与图上橙色点一一对应。
          {actualBaseDate && ` 实盘资产（归一化）以区间内首个实盘记录日 ${actualBaseDate} 为 1.0，与红线基准日（${m.start || '—'}）不一定相同；未扣除出入金，不是策略收益率。`}
          {!hasActual && ' 当前区间没有实盘对照点，橙线不显示。'}
          {m.actual_points ? ` 实盘区间变动 ${pctText(m.actual_total_return_pct)}。` : ' 实盘资产点由 18:00 盘后对账逐日积累。'}
        </Text>
      </div>
    </Card>
  )
}
