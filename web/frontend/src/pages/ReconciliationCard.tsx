import { useEffect, useState } from 'react'
import {
  Alert,
  Button,
  Card,
  Collapse,
  Descriptions,
  Empty,
  Select,
  Space,
  Table,
  Tag,
  Tooltip,
  Typography,
} from 'antd'
import { ReloadOutlined } from '@ant-design/icons'
import type { ColumnsType } from 'antd/es/table'
import { api, type OrderRow, type ReconciliationDoc } from '../api'
import { formatDateTime } from '../datetime'

const { Text, Paragraph } = Typography

type Dict = Record<string, unknown>
type DiffRow = { code?: string; shadow_weight?: number; actual_weight?: number; delta?: number }
type UnfilledRow = {
  order_id?: string
  code?: string
  direction?: string
  status?: string
  price?: number
  reject_reason?: string
}
// 当日订单改为实时查订单表，行类型与订单列表一致。
type OrderItemRow = OrderRow

function rec(value: unknown): Dict {
  return value && typeof value === 'object' && !Array.isArray(value) ? (value as Dict) : {}
}
function arr<T>(value: unknown): T[] {
  return Array.isArray(value) ? (value as T[]) : []
}
function num(value: unknown): number | null {
  const n = Number(value)
  return value == null || value === '' || !Number.isFinite(n) ? null : n
}
function pct(value: unknown): string {
  const n = num(value)
  return n === null ? '—' : `${(n * 100).toFixed(2)}%`
}
function signedPct(value: unknown): string {
  const n = num(value)
  return n === null ? '—' : `${n > 0 ? '+' : ''}${(n * 100).toFixed(2)}%`
}
function str(value: unknown): string {
  return value == null || value === '' ? '—' : String(value)
}

const RISK: Record<string, { color: string; text: string }> = {
  high: { color: 'error', text: '高风险' },
  medium: { color: 'warning', text: '中风险' },
  low: { color: 'success', text: '低风险' },
  none: { color: 'default', text: '无风险' },
}

type StatusLabel = { text: string; color: string }

// 与 OrdersPage 状态列的 RECON_STATUS 同一套口径：18:00 回写的订单终态。
// 直接把英文 key 打在页面上会像报错信息，这里统一中文化并给语义色。
const RECON_LABELS: Record<string, StatusLabel> = {
  filled: { text: '已成交', color: 'success' },
  partial: { text: '部分成交', color: 'processing' },
  unfilled: { text: '未成交', color: 'warning' },
  rejected: { text: '拒单', color: 'error' },
  cancelled: { text: '已撤单', color: 'default' },
  cancel_failed: { text: '撤单失败', color: 'error' },
  limit_blocked: { text: '涨跌停拦截', color: 'error' },
  unknown: { text: '待核对', color: 'default' },
}

const ORDER_STATUS_LABELS: Record<string, StatusLabel> = {
  created: { text: '已创建', color: 'default' },
  pending: { text: '待提交', color: 'processing' },
  submitting: { text: '提交中', color: 'processing' },
  submitted: { text: '已提交', color: 'processing' },
  partial: { text: '部分成交', color: 'processing' },
  partial_filled: { text: '部分成交', color: 'processing' },
  filled: { text: '已成交', color: 'success' },
  cancelled: { text: '已撤单', color: 'default' },
  rejected: { text: '拒单', color: 'error' },
  cancel_failed: { text: '撤单失败', color: 'error' },
  failed: { text: '失败', color: 'error' },
  error: { text: '错误', color: 'error' },
}

const DIFF_COLUMNS: ColumnsType<DiffRow> = [
  { title: '代码', dataIndex: 'code', key: 'code', width: 130, render: (v) => <Text code>{str(v)}</Text> },
  { title: '影子权重', dataIndex: 'shadow_weight', key: 'shadow_weight', width: 130, render: (v) => pct(v) },
  { title: '实盘权重', dataIndex: 'actual_weight', key: 'actual_weight', width: 130, render: (v) => pct(v) },
  {
    title: <Tooltip title="实盘权重 − 影子权重，按绝对值倒序">偏离</Tooltip>,
    dataIndex: 'delta', key: 'delta', width: 140,
    render: (v) => {
      const n = num(v)
      const color = n === null ? 'default' : Math.abs(n) >= 0.1 ? 'error' : Math.abs(n) >= 0.01 ? 'warning' : 'default'
      return <Tag color={color}>{signedPct(v)}</Tag>
    },
  },
]

const UNFILLED_COLUMNS: ColumnsType<UnfilledRow> = [
  { title: 'order_id', dataIndex: 'order_id', key: 'order_id', width: 230, render: (v) => <Text code>{str(v)}</Text> },
  { title: '代码', dataIndex: 'code', key: 'code', width: 110, render: (v) => str(v) },
  { title: '方向', dataIndex: 'direction', key: 'direction', width: 90, render: (v) => str(v) },
  { title: '状态', dataIndex: 'status', key: 'status', width: 120, render: (v) => {
    const label = ORDER_STATUS_LABELS[str(v)]
    return label ? <Tag color={label.color}>{label.text}</Tag> : <Tag>{str(v)}</Tag>
  } },
  { title: '委托价', dataIndex: 'price', key: 'price', width: 110, render: (v) => (num(v) === null ? '—' : num(v)!.toFixed(3)) },
  { title: '拒单原因', dataIndex: 'reject_reason', key: 'reject_reason', ellipsis: true, render: (v) => str(v) },
]

const ORDER_ITEM_COLUMNS: ColumnsType<OrderItemRow> = [
  { title: 'order_id', dataIndex: 'order_id', key: 'order_id', width: 210, render: (v) => <Text code>{str(v)}</Text> },
  { title: '代码', dataIndex: 'stock_code', key: 'stock_code', width: 110, render: (v) => <Text code>{str(v)}</Text> },
  {
    title: '方向', dataIndex: 'direction', key: 'direction', width: 84,
    render: (v) => {
      const d = str(v)
      const color = d === 'buy' ? 'error' : d === 'sell' ? 'success' : 'default'
      const label = d === 'buy' ? '买入' : d === 'sell' ? '卖出' : d
      return <Tag color={color}>{label}</Tag>
    },
  },
  { title: '委托量', dataIndex: 'volume', key: 'volume', width: 100, render: (v) => (num(v) === null ? '—' : String(v)) },
  { title: '委托价', dataIndex: 'price', key: 'price', width: 100, render: (v) => (num(v) === null ? '—' : num(v)!.toFixed(3)) },
  { title: '成交量', dataIndex: 'filled_volume', key: 'filled_volume', width: 100, render: (v) => (num(v) === null ? '—' : String(v)) },
  { title: '成交价', dataIndex: 'filled_price', key: 'filled_price', width: 100, render: (v) => (num(v) === null ? '—' : num(v)!.toFixed(3)) },
  {
    title: '状态', dataIndex: 'status', key: 'status', width: 110,
    render: (v) => {
      const label = ORDER_STATUS_LABELS[str(v)]
      return label ? <Tag color={label.color}>{label.text}</Tag> : <Tag>{str(v)}</Tag>
    },
  },
  { title: '下单时间', dataIndex: 'created_at', key: 'created_at', width: 175, render: (v) => formatDateTime(v) || '—' },
  { title: '拒单原因', dataIndex: 'reject_reason', key: 'reject_reason', ellipsis: true, render: (v) => str(v) },
]

function ReasonTags({ map, empty, labels, unit = '笔' }: {
  map: Record<string, unknown>
  empty: string
  labels?: Record<string, StatusLabel>
  unit?: string
}) {
  const entries = Object.entries(map || {})
  if (!entries.length) return <Text type="secondary">{empty}</Text>
  return (
    <Space wrap size={[4, 4]}>
      {entries.map(([key, value]) => {
        const label = labels?.[key]
        return (
          <Tooltip key={key} title={label ? undefined : `原始状态：${key}`}>
            <Tag color={label?.color}>{label?.text ?? key} · {str(value)} {unit}</Tag>
          </Tooltip>
        )
      })}
    </Space>
  )
}

// 降级/手动运行（--no-llm、委托读取失败、AI 跳过）会把同日正式结论覆盖，
// 页面上表现为 AI 结论空白、委托汇总为 0。这里显式提示，不再让人误读成
// 「对账出错」或「今天没数据」。
function degradedReason(doc: ReconciliationDoc): string | null {
  const msg = String(doc.message || '')
  const bits: string[] = []
  if (/--no-llm|AI跳过|AI结论=跳过/.test(msg)) bits.push('AI 分析被跳过，结论区为空')
  if (/读取失败/.test(msg)) bits.push('今日委托读取失败，委托汇总与逐笔明细不完整')
  if (!doc.pushed) bits.push('未推送企微')
  if (!bits.length) return null
  return `${bits.join('；')}。本次为降级/手动运行，数据按当日实际采集结果生成。`
}

function Body({ doc }: { doc: ReconciliationDoc }) {
  const analysis = rec(doc.analysis)
  const tracking = rec(doc.shadow_tracking)
  const orders = rec(doc.orders)
  const shadow = rec(doc.shadow)
  const limits = rec(doc.limit_blocks)
  const recon = rec(doc.order_reconciliation)

  // 逐笔委托明细实时取自订单表：日结文档只保留 orders 汇总，不再固化 items。
  // 按 trade_date 查，切换交易日时重新拉取；订单表状态会被持续回写，实时数据才准。
  const [liveOrders, setLiveOrders] = useState<OrderRow[]>([])
  const [ordersLoading, setOrdersLoading] = useState(false)
  useEffect(() => {
    const day = doc.trade_date
    if (!day) return
    let cancelled = false
    setOrdersLoading(true)
    api.listOrders({ trade_date: day, limit: 500 })
      .then((res) => { if (!cancelled) setLiveOrders(res.items || []) })
      .catch(() => { if (!cancelled) setLiveOrders([]) })
      .finally(() => { if (!cancelled) setOrdersLoading(false) })
    return () => { cancelled = true }
  }, [doc.trade_date])

  const risk = analysis.risk_level
    ? (RISK[String(analysis.risk_level)] ?? { color: 'default', text: str(analysis.risk_level) })
    : { color: 'default', text: 'AI 未分析' }
  const diffRows = arr<DiffRow>(tracking.rows)
  const unfilled = arr<UnfilledRow>(doc.orders_unfilled_or_failed)
  const orderItems = liveOrders
  const issues = arr<string>(analysis.issues)
  const failed = String(doc.status || '').toLowerCase() === 'error'
  const degraded = failed ? null : degradedReason(doc)

  return (
    <div className="page-stack">
      {failed && (
        <Alert
          type="error"
          showIcon
          title="本次复盘为失败运行，对账结论无效"
          description={`${str(doc.message)}。失败运行已不再生成对账数据；这条若为历史残留，请勿作为对账结果使用。`}
        />
      )}
      {degraded && <Alert type="warning" showIcon title="本次对账为降级/手动运行" description={degraded} />}
      <Descriptions size="small" bordered column={3} items={[
        { key: 'day', label: '交易日', children: str(doc.trade_date) },
        { key: 'generated', label: '生成时间', children: formatDateTime(doc.generated_at) || '—' },
        { key: 'risk', label: 'AI 风险等级', children: <Tag color={risk.color}>{risk.text}</Tag> },
        { key: 'cash', label: '现金占比', children: pct(tracking.cash_pct) },
        { key: 'limit', label: '涨跌停拦截', children: `${str(limits.count ?? 0)} 条` },
        { key: 'pushed', label: '企微推送', children: <Tag color={doc.pushed ? 'success' : 'default'}>{doc.pushed ? '已推送' : '未推送'}</Tag> },
        { key: 'recon', label: '订单回写', children: `${str(recon.total ?? 0)} 笔（精确 ${str(recon.blocks_exact_by_order_id ?? 0)}）` },
        { key: 'ordertotal', label: '当日委托', children: str(orders.total ?? 0) },
        { key: 'holdings', label: '影子账持仓', children: str(shadow.holding_count ?? 0) },
        { key: 'actual', label: '实盘持仓可用', children: <Tag color={tracking.actual_available ? 'success' : 'warning'}>{tracking.actual_available ? '是' : '否'}</Tag> },
      ]} />

      {(Boolean(analysis.summary) || issues.length > 0 || Boolean(analysis.recommendation)) && (
        <div>
          <Text strong>AI 复盘结论</Text>
          {Boolean(analysis.summary) && <Paragraph style={{ margin: '4px 0' }}>{String(analysis.summary)}</Paragraph>}
          {issues.length > 0 && (
            <ul style={{ margin: '4px 0', paddingLeft: 20 }}>
              {issues.map((issue, i) => <li key={i}>{String(issue)}</li>)}
            </ul>
          )}
          {Boolean(analysis.recommendation) && (
            <Text type="secondary">建议：{String(analysis.recommendation)}</Text>
          )}
        </div>
      )}

      <div>
        <Space style={{ marginBottom: 8 }}>
          <Text strong>影子账 vs 实盘权重</Text>
          <Text type="secondary">{diffRows.length} 只 · 按偏离绝对值排序</Text>
        </Space>
        <Table
          rowKey={(r, i) => String(r.code ?? i)}
          size="small"
          pagination={false}
          columns={DIFF_COLUMNS}
          dataSource={diffRows}
          scroll={{ x: 'max-content' }}
          locale={{ emptyText: '暂无权重明细' }}
        />
        {(arr<string>(tracking.only_in_shadow).length > 0 || arr<string>(tracking.only_in_actual).length > 0) && (
          <Space wrap style={{ marginTop: 8 }}>
            {arr<string>(tracking.only_in_shadow).length > 0 && (
              <Text type="secondary">仅影子账：{arr<string>(tracking.only_in_shadow).join('、')}</Text>
            )}
            {arr<string>(tracking.only_in_actual).length > 0 && (
              <Text type="secondary">仅实盘：{arr<string>(tracking.only_in_actual).join('、')}</Text>
            )}
          </Space>
        )}
      </div>

      <div>
        <Space style={{ marginBottom: 8 }}>
          <Text strong>订单</Text>
          <Text type="secondary">{orderItems.length} 笔 · 实时取自订单表，与影子账目标对照</Text>
        </Space>
        <Table
          rowKey={(r, i) => String(r.order_id ?? r.id ?? i)}
          size="small"
          pagination={false}
          loading={ordersLoading}
          columns={ORDER_ITEM_COLUMNS}
          dataSource={orderItems}
          scroll={{ x: 'max-content' }}
          locale={{ emptyText: '当日无委托记录（订单表实时查询）' }}
        />
      </div>

      <div>
        <Space style={{ marginBottom: 8 }}>
          <Text strong>未成交 / 失败订单</Text>
          <Text type="secondary">{unfilled.length} 笔</Text>
        </Space>
        <Table
          rowKey={(r, i) => String(r.order_id ?? i)}
          size="small"
          pagination={false}
          columns={UNFILLED_COLUMNS}
          dataSource={unfilled}
          scroll={{ x: 'max-content' }}
          locale={{ emptyText: '当日无未成交/失败订单' }}
        />
      </div>

      <Space direction="vertical" size={8} style={{ width: '100%' }}>
        <div>
          <Text strong style={{ marginRight: 8 }}>拦截原因</Text>
          <ReasonTags map={rec(limits.by_reason)} empty="无拦截记录" unit="条" />
        </div>
        <div>
          <Tooltip title="18:00 盘后按 status / 成交量 / 拦截留痕给每笔今日订单分类；这是统计结果，不是报错">
            <Text strong style={{ marginRight: 8 }}>订单回写终态</Text>
          </Tooltip>
          <ReasonTags map={rec(recon.by_status)} empty="未完成回写" labels={RECON_LABELS} />
        </div>
        <div>
          <Text strong style={{ marginRight: 8 }}>委托状态</Text>
          <ReasonTags map={rec(orders.by_status)} empty="无委托" labels={ORDER_STATUS_LABELS} />
        </div>
      </Space>

      <Collapse size="small" items={[
        {
          key: 'raw',
          label: '原始数据与附注',
          children: (
            <div className="page-stack">
              {doc.message && <Text type="secondary">{doc.message}</Text>}
              {doc.daily_summary_path && (
                <Text type="secondary">日结摘要：<Text code copyable>{doc.daily_summary_path}</Text></Text>
              )}
              {doc.intraday_profit_note && <Text type="secondary">{doc.intraday_profit_note}</Text>}
              {Boolean(tracking.actual_error) && <Text type="danger">实盘持仓读取失败：{str(tracking.actual_error)}</Text>}
              {Boolean(recon.error) && <Text type="danger">订单回写失败：{str(recon.error)}</Text>}
              <pre className="mono job-pre" style={{ maxHeight: 320, overflow: 'auto' }}>
                {JSON.stringify({ status: doc.status, push_skip_reason: doc.push_skip_reason, tasks: doc.tasks }, null, 2)}
              </pre>
            </div>
          ),
        },
      ]} />
    </div>
  )
}

export default function ReconciliationCard() {
  const [days, setDays] = useState<ReconciliationDoc[]>([])
  const [selected, setSelected] = useState('')
  const [doc, setDoc] = useState<ReconciliationDoc | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')

  async function loadDays(preferred?: string) {
    setLoading(true)
    try {
      const res = await api.listReconciliations(30)
      const items = res.items || []
      setDays(items)
      const day = preferred || items[0]?.trade_date || ''
      setSelected(day)
      setDoc(day ? await api.getReconciliation(day) : null)
      setError('')
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setLoading(false)
    }
  }

  async function selectDay(day: string) {
    setSelected(day)
    setLoading(true)
    try {
      setDoc(await api.getReconciliation(day))
      setError('')
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    void loadDays()
  }, [])

  return (
    <Card
      className="panel-card"
      title="日结对账"
      extra={
        <Space>
          <Select
            value={selected || undefined}
            placeholder="选择交易日"
            style={{ width: 170 }}
            loading={loading}
            options={days.map((d) => ({
              label: `${d.trade_date}`,
              value: d.trade_date,
            }))}
            onChange={(v) => void selectDay(v)}
          />
          <Button icon={<ReloadOutlined />} size="small" onClick={() => void loadDays(selected)} loading={loading}>
            刷新
          </Button>
        </Space>
      }
    >
      {error && <Alert type="error" showIcon closable title={error} onClose={() => setError('')} />}
      {!doc && !error && !loading && (
        <Empty description="暂无对账记录（18:00 盘后复盘生成，按交易日一天一条）" />
      )}
      {doc && <Body doc={doc} />}
    </Card>
  )
}
