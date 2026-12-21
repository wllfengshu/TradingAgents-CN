import { useEffect, useRef, useState } from 'react'
import {
  Alert,
  Button,
  Card,
  Collapse,
  DatePicker,
  Descriptions,
  Divider,
  Drawer,
  Form,
  Input,
  Popconfirm,
  Segmented,
  Space,
  Table,
  Tag,
  Tooltip,
  Typography,
  message,
} from 'antd'
import { PlayCircleOutlined, ReloadOutlined, SearchOutlined } from '@ant-design/icons'
import type { ColumnsType } from 'antd/es/table'
import dayjs from 'dayjs'
import { useNavigate } from 'react-router-dom'
import { formatDateTime, shanghaiToday } from '../datetime'
import { api, type JobInfo, type OrderRow } from '../api'
import PerformanceCard from './PerformanceCard'
import ReconciliationCard from './ReconciliationCard'

const { Title, Paragraph, Text } = Typography

// pipeline.py execute_full_pipeline 实际会返回的 execution.status 取值。
// 之前页面只看外层 job.status（任务本身有没有跑完，不代表真的下单成功），
// 2026-12-09 实测过一次：job.status=ok 但 execution.status=failed（市场
// 午休拒绝提交，orders_submitted=0），页面却弹了绿色"下单完成"——对着真实
// 资金操作，这个误导必须修，现在按 execution.status 本身判断提示颜色。
const EXEC_OK_STATUSES = new Set(['success', 'no_orders', 'no_target'])
const EXEC_WARN_STATUSES = new Set(['partial'])

// 面板里只预览最近 100 行，完整记录在磁盘上的日志文件里（见下面
// logFileOf）——这个数字和展示的内容必须对得上，不能像之前那样标签写的
// 条数和实际渲染的条数不一致。
const LOG_PREVIEW_LINES = 100

function logsLabel(total: number): string {
  if (total <= LOG_PREVIEW_LINES) return `日志 ${total} 条`
  return `日志最近 ${LOG_PREVIEW_LINES} 条（共 ${total} 条，完整记录见下方文件路径）`
}

// execute_orders 在 signal_service.py 里把日志文件的
// 完整路径放进了 job.result.log_file（成功时），失败时这行路径也会作为一条
// 普通日志出现在 job.logs 里（"日志文件: ..."），所以这里兜底从日志行里提取。
function logFileOf(job: JobInfo): string | null {
  const direct = (job.result as { log_file?: string } | undefined)?.log_file
  if (direct) return direct
  const line = (job.logs || []).find((l) => l.includes('日志文件:'))
  if (!line) return null
  const idx = line.indexOf('日志文件:')
  return line.slice(idx + '日志文件:'.length).trim() || null
}

function execJobTagColor(status: string) {
  if (status === 'error') return 'error'
  if (status === 'ok') return 'success'
  if (status === 'running' || status === 'queued') return 'processing'
  return 'default'
}

function execStatusTagColor(status: string) {
  if (EXEC_OK_STATUSES.has(status)) return 'success'
  if (EXEC_WARN_STATUSES.has(status)) return 'warning'
  return 'error'
}

// ---- 订单 / 委托 / 成交 1:N 明细 ---------------------------------------------
// 订单页的聚合视图由 /api/orders?view=aggregate 返回，字段可能是缺省的（历史
// 文档），所以全部按 unknown 安全取值，不让一条脏数据把整张表搞崩。
type OrderFill = {
  broker_trade_id?: string
  filled_price?: number
  filled_volume?: number
  filled_amount?: number
  trade_time?: string
  commission_id?: string
  xt_order_id?: number | string
}
type OrderCommission = {
  commission_id?: string
  xt_order_id?: number | string
  status?: string
  batch?: string
  price?: number
  volume?: number
  submitted_at?: string
  filled_volume?: number
  fills?: OrderFill[]
}
type ShadowRef = {
  trade_date?: string
  code?: string
  weight?: number | null
  match?: string
  snapshot_file?: string
  origin_order_id?: string
}

function asArray<T>(value: unknown): T[] {
  return Array.isArray(value) ? (value as T[]) : []
}
function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' ? (value as Record<string, unknown>) : {}
}
function num(value: unknown): number | null {
  const n = Number(value)
  return value == null || value === '' || !Number.isFinite(n) ? null : n
}
function fmtNum(value: unknown, digits = 2): string {
  const n = num(value)
  return n === null ? '—' : n.toLocaleString('zh-CN', { maximumFractionDigits: digits })
}
function fmtPrice(value: unknown): string {
  const n = num(value)
  return n === null ? '—' : n.toFixed(3)
}
function fmtTime(value: unknown): string {
  return value ? formatDateTime(String(value)) : '—'
}
function dash(value: unknown): string {
  return value === null || value === undefined || value === '' ? '—' : String(value)
}

const SHADOW_MATCH: Record<string, { color: string; text: string; hint: string }> = {
  matched: { color: 'success', text: '命中影子账', hint: '该订单对应影子账当日的一条目标持仓记录' },
  absent: { color: 'warning', text: '影账未包含', hint: '影子账当日没有该代码：多为卖出清仓单（目标权重=0）' },
  none: { color: 'default', text: '非影账驱动', hint: '日内风控 / 撤挂重挂 / TWAP 子单等任务单' },
}

// 18:00 盘后复盘回写到 zstock_orders 的订单级对账终态；盘中还没有这个字段，
// 不显示角标即可，不额外占一列（盘后才有值，盘中全天会是空列）。
const RECON_STATUS: Record<string, { color: string; text: string }> = {
  filled: { color: 'success', text: '对账·已成交' },
  partial: { color: 'processing', text: '对账·部分成交' },
  unfilled: { color: 'warning', text: '对账·未成交' },
  rejected: { color: 'error', text: '对账·拒单' },
  cancelled: { color: 'default', text: '对账·已撤' },
  limit_blocked: { color: 'error', text: '对账·被拦截' },
  unknown: { color: 'default', text: '对账·待核对' },
}

function reconBadge(o: OrderRow) {
  return RECON_STATUS[String(o.reconcile_status || '')]
}

// 展开行只预览最近 3 笔，完整 1:N 列表交给「查看全部」抽屉，避免展开行无限拉长。
const PREVIEW_ROWS = 3

// 主表只保留「委托台账 / 成交台账」入口，完整明细走「查看全部」抽屉。

function ViewAllCell({ count, label, onClick }: {
  count: number
  label: string
  onClick: () => void
}) {
  return (
    <Space direction="vertical" size={0}>
      <Text type="secondary" style={{ fontSize: 12 }}>{label} {count} 笔</Text>
      <Button type="link" size="small" style={{ padding: 0, height: 'auto' }} onClick={onClick}>
        查看全部
      </Button>
    </Space>
  )
}

type DetailKind = 'orders' | 'commissions' | 'fills'
type DetailView = { kind: DetailKind; record: OrderRow } | null

const DETAIL_TITLE: Record<DetailKind, string> = {
  orders: '关联订单',
  commissions: '委托明细',
  fills: '成交明细',
}

const COMMISSION_COLUMNS: ColumnsType<OrderCommission> = [
  { title: '委托号', dataIndex: 'commission_id', key: 'commission_id', width: 220, render: (v) => <Text code>{dash(v)}</Text> },
  {
    title: <Tooltip title="QMT 桥返回的委托编号：正数为券商柜台委托号，负数为桥入队队列序号；撤单与成交回报靠它回定位委托">QMT 委托号</Tooltip>,
    dataIndex: 'xt_order_id', key: 'xt_order_id', width: 130, render: (v) => dash(v),
  },
  { title: '批次', dataIndex: 'batch', key: 'batch', width: 160, render: (v) => dash(v) },
  { title: '委托数量', dataIndex: 'volume', key: 'volume', width: 110, render: (v) => fmtNum(v, 0) },
  { title: '委托价格', dataIndex: 'price', key: 'price', width: 110, render: (v) => fmtPrice(v) },
  { title: '委托金额', key: 'amount', width: 130, render: (_, c) => {
    const p = num(c.price)
    const v = num(c.volume)
    return p === null || v === null ? '—' : fmtNum(p * v)
  } },
  { title: '委托提交时间', dataIndex: 'submitted_at', key: 'submitted_at', width: 190, render: (v) => fmtTime(v) },
  { title: '已成交量', dataIndex: 'filled_volume', key: 'filled_volume', width: 100, render: (v) => fmtNum(v, 0) },
  { title: '状态', dataIndex: 'status', key: 'status', width: 110, render: (v) => <Tag>{dash(v)}</Tag> },
]

const FILL_COLUMNS: ColumnsType<OrderFill> = [
  { title: '成交号', dataIndex: 'broker_trade_id', key: 'broker_trade_id', width: 180, render: (v) => <Text code>{dash(v)}</Text> },
  { title: '委托号', dataIndex: 'commission_id', key: 'commission_id', width: 220, render: (v) => dash(v) },
  { title: '成交价', dataIndex: 'filled_price', key: 'filled_price', width: 110, render: (v) => fmtPrice(v) },
  { title: '成交量', dataIndex: 'filled_volume', key: 'filled_volume', width: 110, render: (v) => fmtNum(v, 0) },
  { title: '成交金额', dataIndex: 'filled_amount', key: 'filled_amount', width: 140, render: (v) => fmtNum(v) },
  { title: '成交时间', dataIndex: 'trade_time', key: 'trade_time', width: 190, render: (v) => fmtTime(v) },
]

const RELATED_ORDER_COLUMNS: ColumnsType<OrderRow> = [
  { title: 'order_id', key: 'order_id', width: 230, render: (_, o) => <Text code copyable={{ text: String(o.order_id ?? o.id) }}>{dash(o.order_id ?? o.id)}</Text> },
  { title: '代码', key: 'code', width: 110, render: (_, o) => <Text code>{dash(o.stock_code ?? o.code ?? o.broker_code)}</Text> },
  { title: '方向', key: 'direction', width: 90, render: (_, o) => dash(o.side ?? o.direction) },
  { title: '状态', key: 'status', width: 120, render: (_, o) => <Tag>{dash(o.status)}</Tag> },
  { title: '订单生成时间', key: 'created_at', width: 190, render: (_, o) => fmtTime(o.created_at) },
  { title: '委托/成交笔数', key: 'counts', width: 140, render: (_, o) => `${Number(o.commission_count ?? 0)} / ${Number(o.fill_count ?? 0)}` },
  // 同组订单必然由同一条影子账记录派生，shadow_ref 是恒定值，
  // 已在主表与展开行 Descriptions 展示，这里不再重复一列。
]

// 订单与影子账记录 1:1，但一条影子账记录当天会派生多个订单（父单、TWAP 子单、
// 补发批次、NOON/INTRADAY/TAIL 风控与撤挂单），所以从影子账行看订单是 1:N。
// 后端 aggregate_order 给出 order_group_key，前端在当前结果集内按它归并。
function relatedOrdersOf(record: OrderRow, items: OrderRow[]): OrderRow[] {
  const key = String(record.order_group_key ?? '')
  if (!key) return [record]
  const same = items.filter((o) => String(o.order_group_key ?? '') === key)
  return same.length ? same : [record]
}

function DetailTable<T>({ rows, columns, rowKey, empty, onViewAll, label }: {
  rows: T[]
  columns: ColumnsType<T>
  rowKey: (row: T, index?: number) => string
  empty: string
  onViewAll: () => void
  label: string
}) {
  const preview = rows.slice(-PREVIEW_ROWS)
  return (
    <div>
      <Space style={{ marginBottom: 8 }}>
        <Text strong>{label}（{rows.length} 笔，预览最近 {preview.length} 笔）</Text>
        <Button type="link" size="small" onClick={onViewAll}>
          查看全部{rows.length > PREVIEW_ROWS ? `（${rows.length}）` : ''}
        </Button>
      </Space>
      <Table
        rowKey={rowKey}
        size="small"
        pagination={false}
        columns={columns}
        dataSource={preview}
        scroll={{ x: 'max-content' }}
        locale={{ emptyText: empty }}
      />
    </div>
  )
}

function OrderDetail({ record, related, onViewAll }: {
  record: OrderRow
  related: OrderRow[]
  onViewAll: (kind: DetailKind) => void
}) {
  const commissions = asArray<OrderCommission>(record.commissions)
  const fills = asArray<OrderFill>(record.fills)
  const ref = asRecord(record.shadow_ref) as unknown as ShadowRef
  return (
    <div className="page-stack">
      <Descriptions size="small" bordered column={4} items={[
        { key: 'ref', label: '影子账交易日', children: dash(ref.trade_date) },
        { key: 'weight', label: '影账目标权重', children: ref.weight == null ? '—' : `${(Number(ref.weight) * 100).toFixed(2)}%` },
        { key: 'file', label: '快照文件', children: <Text code>{dash(ref.snapshot_file)}</Text> },
        { key: 'origin', label: '父订单', children: dash(record.origin_order_id ?? ref.origin_order_id) },
        // 组合级对账结论（L1 跟踪误差、AI 结论等）一天一条，在页面下方
        // 「日结对账」卡片；这里只放本订单自己的盘后回写结果。
        { key: 'recon', label: '盘后对账', children: (() => {
          const badge = reconBadge(record)
          return badge ? <Tag color={badge.color}>{badge.text}</Tag> : <Text type="secondary">未回写</Text>
        })() },
        { key: 'recon_at', label: '对账时间', children: fmtTime(record.reconciled_at) },
        { key: 'recon_day', label: '对账交易日', children: dash(record.reconcile_trade_date) },
        { key: 'recon_reason', label: '拦截/拒单原因', children: dash(record.limit_block_reason || record.reject_reason) },
      ]} />
      <DetailTable
        rows={related}
        columns={RELATED_ORDER_COLUMNS}
        rowKey={(o, i) => String(o.id ?? o.order_id ?? i)}
        empty="暂无关联订单"
        label="同组订单（同一影子账记录派生）"
        onViewAll={() => onViewAll('orders')}
      />
      <Divider style={{ margin: '4px 0' }} />
      <DetailTable
        rows={commissions}
        columns={COMMISSION_COLUMNS}
        rowKey={(c, i) => String(c.commission_id ?? c.xt_order_id ?? i)}
        empty="暂无委托记录（历史订单未记录委托台账）"
        label="委托明细（一笔订单可对应多笔委托）"
        onViewAll={() => onViewAll('commissions')}
      />
      <DetailTable
        rows={fills}
        columns={FILL_COLUMNS}
        rowKey={(f, i) => String(f.broker_trade_id ?? i)}
        empty="暂无成交明细"
        label="成交明细（加权均价与成交金额由这些逐笔汇总）"
        onViewAll={() => onViewAll('fills')}
      />
    </div>
  )
}

function DetailDrawer({ view, items, onClose }: {
  view: DetailView
  items: OrderRow[]
  onClose: () => void
}) {
  const record = view?.record
  const related = record ? relatedOrdersOf(record, items) : []
  const commissions = asArray<OrderCommission>(record?.commissions)
  const fills = asArray<OrderFill>(record?.fills)
  const count = view?.kind === 'orders' ? related.length
    : view?.kind === 'commissions' ? commissions.length : fills.length
  return (
    <Drawer
      title={
        <Space>
          <Text strong>{view ? DETAIL_TITLE[view.kind] : '明细'}</Text>
          <Tag>共 {count} 笔</Tag>
          {record && <Text type="secondary" code style={{ fontSize: 12 }}>{dash(record.order_id ?? record.id)}</Text>}
        </Space>
      }
      open={!!view}
      onClose={onClose}
      size={1000}
    >
      {view?.kind === 'orders' && (
        <Table
          rowKey={(o, i) => String(o.id ?? o.order_id ?? i)}
          size="small"
          columns={RELATED_ORDER_COLUMNS}
          dataSource={related}
          scroll={{ x: 'max-content' }}
          pagination={{ pageSize: 20, hideOnSinglePage: true }}
          locale={{ emptyText: '暂无关联订单' }}
        />
      )}
      {view?.kind === 'commissions' && (
        <Table
          rowKey={(c, i) => String(c.commission_id ?? c.xt_order_id ?? i)}
          size="small"
          columns={COMMISSION_COLUMNS}
          dataSource={commissions}
          scroll={{ x: 'max-content' }}
          pagination={{ pageSize: 20, hideOnSinglePage: true }}
          locale={{ emptyText: '暂无委托记录（历史订单未记录委托台账）' }}
        />
      )}
      {view?.kind === 'fills' && (
        <Table
          rowKey={(f, i) => String(f.broker_trade_id ?? i)}
          size="small"
          columns={FILL_COLUMNS}
          dataSource={fills}
          scroll={{ x: 'max-content' }}
          pagination={{ pageSize: 20, hideOnSinglePage: true }}
          locale={{ emptyText: '暂无成交明细' }}
        />
      )}
    </Drawer>
  )
}

export default function OrdersPage() {
  const navigate = useNavigate()
  const [items, setItems] = useState<OrderRow[]>([])
  const [code, setCode] = useState('')
  const [tradeDate, setTradeDate] = useState(shanghaiToday())
  const [quick, setQuick] = useState<'all' | 'today'>('today')
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(false)
  const [detailView, setDetailView] = useState<DetailView>(null)

  const [execJob, setExecJob] = useState<JobInfo | null>(null)
  const [execBusy, setExecBusy] = useState(false)
  const pollRef = useRef<ReturnType<typeof setInterval> | null>(null)

  // 快捷筛选项改变时立即重查；setState 是异步的，所以用 override 传本次的
  // trade_date，不依赖下一轮的 state。
  async function load(override?: { trade_date?: string }) {
    setLoading(true)
    try {
      setError('')
      const res = await api.listOrders({
        code: code || undefined,
        trade_date: override ? override.trade_date : (tradeDate || undefined),
        limit: 500,
      })
      setItems(res.items)
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setLoading(false)
    }
  }

  function applyQuick(next: 'all' | 'today') {
    const day = next === 'today' ? shanghaiToday() : ''
    setQuick(next)
    setTradeDate(day)
    void load({ trade_date: day || undefined })
  }

  function stopPolling() {
    if (pollRef.current) {
      clearInterval(pollRef.current)
      pollRef.current = null
    }
  }

  // "立即下单"：盯住 job 直到终态
  // 的逻辑，只是轮询间隔、结果字段名（execution / session）和提示文案不同。
  // 2026-12-10 新增：之前这段逻辑各写一份，刷新页面后 execJob/sessionJob
  // 状态清空，之前点的任务结果就看不到了——job 本身在后端一直保留（内存 +
  // Mongo 落库，GET /api/jobs 能查到），只是前端没有在挂载时去问一下。
  // 现在拆成 attachJob，挂载时和点击按钮时都调它，挂载时额外传
  // silentIfTerminal=true：job 如果已经是终态（ok/error），只恢复显示，
  // 不弹"下单完成"这种提示——那个提示应该只在用户点完等着看结果时弹一次，
  // 不该在刷新页面时对一个早就看过的结果重新弹。
  function attachJob(
    jobId: string,
    setJob: (j: JobInfo | null) => void,
    setBusy: (b: boolean) => void,
    pollRefObj: typeof pollRef,
    resultKey: 'execution',
    label: string,
    intervalMs: number,
    silentIfTerminal: boolean,
  ) {
    const stop = () => {
      if (pollRefObj.current) {
        clearInterval(pollRefObj.current)
        pollRefObj.current = null
      }
    }
    const announce = (job: JobInfo) => {
      if (job.status === 'ok') {
        const result = (job.result as Record<string, { status?: string; error?: string }> | undefined)?.[
          resultKey
        ]
        const resultStatus = result?.status ?? 'unknown'
        if (EXEC_OK_STATUSES.has(resultStatus)) {
          message.success(`${label}完成 · status=${resultStatus}`)
        } else if (EXEC_WARN_STATUSES.has(resultStatus)) {
          message.warning(`${label}部分完成 · status=${resultStatus}`)
        } else {
          message.error(`${label}未成功 · status=${resultStatus}${result?.error ? `：${result.error}` : ''}`)
        }
      } else {
        message.error(`${label}失败：${job.message || '未知错误'}`)
      }
    }
    const tick = async () => {
      try {
        const job = await api.getJob(jobId)
        setJob(job)
        if (job.status === 'ok' || job.status === 'error') {
          stop()
          setBusy(false)
          announce(job)
          void load()
        }
      } catch (e) {
        stop()
        setBusy(false)
        setError(e instanceof Error ? e.message : String(e))
      }
    }
    void (async () => {
      try {
        const job = await api.getJob(jobId)
        setJob(job)
        if (job.status === 'ok' || job.status === 'error') {
          setBusy(false)
          if (!silentIfTerminal) announce(job)
          return
        }
        setBusy(true)
        pollRefObj.current = setInterval(tick, intervalMs)
      } catch (e) {
        setBusy(false)
        setError(e instanceof Error ? e.message : String(e))
      }
    })()
  }

  async function runExecuteOrders() {
    stopPolling()
    setExecBusy(true)
    setExecJob(null)
    try {
      const res = await api.executeOrders({})
      message.info(`已提交下单任务 · job ${res.job_id}`)
      attachJob(res.job_id, setExecJob, setExecBusy, pollRef, 'execution', '下单', 1500, false)
    } catch (e) {
      setExecBusy(false)
      setError(e instanceof Error ? e.message : String(e))
    }
  }

  async function restoreLastOrderJobs() {
    try {
      const res = await api.listJobs()
      const items = res.items || []
      const latestOf = (kind: string) =>
        items
          .filter((j) => j.kind === kind)
          .sort((a, b) => (b.created_at || '').localeCompare(a.created_at || ''))[0]
      const lastExec = latestOf('order_execute')
      if (lastExec) {
        attachJob(lastExec.id, setExecJob, setExecBusy, pollRef, 'execution', '下单', 1500, true)
      }
    } catch {
      // 恢复不到历史任务就当没有，不弹错误打扰用户——这只是"锦上添花"的
      // 体验恢复，不是关键路径。
    }
  }

  useEffect(() => {
    void load()
    void restoreLastOrderJobs()
    return () => {
      stopPolling()
    }
  }, [])

  // 主表全部拍平为普通列，不再有分组表头/主题色；委托/成交只留台账入口，
  // 点「查看全部」看完整明细（展开行只预览 3 笔）。
  const openDetail = (kind: DetailKind, record: OrderRow) => setDetailView({ kind, record })
  const columns: ColumnsType<OrderRow> = [
    {
      title: 'order_id',
      key: 'order_id',
      width: 168,
      render: (_, o) => {
        const oid = dash(o.order_id ?? o.id)
        return (
          <Tooltip title={oid}>
            <Text code ellipsis style={{ maxWidth: 148 }}>{oid}</Text>
          </Tooltip>
        )
      },
    },
    {
      // 代码 + 名称合并成一列：两列并排占宽度，名称多数为空或就是代码本身。
      title: '标的',
      key: 'code',
      width: 130,
      render: (_, o) => {
        const code = String(o.stock_code ?? o.code ?? o.broker_code ?? '')
        const name = String(o.stock_name ?? o.name ?? '').trim()
        return (
          <Space direction="vertical" size={0}>
            <Text code>{code || '—'}</Text>
            {name && name !== code && <Text type="secondary" style={{ fontSize: 12 }}>{name}</Text>}
          </Space>
        )
      },
    },
    {
      title: '数量',
      key: 'volume',
      width: 100,
      align: 'right',
      render: (_, o) => fmtNum(num(o.volume) ?? num(o.qty) ?? num(o.quantity), 0),
    },
    {
      title: <Tooltip title="订单生成时（9:15 按影子账快照）的参考价；历史订单按信号交易日收盘价回填，报单成功后以委托价为准">价格</Tooltip>,
      key: 'price',
      width: 100,
      align: 'right',
      render: (_, o) => fmtPrice(num(o.price)),
    },
    {
      title: <Tooltip title="数量 × 价格（订单快照金额）">总金额</Tooltip>,
      key: 'amount',
      width: 130,
      align: 'right',
      render: (_, o) => {
        const stored = num(o.amount)
        const p = num(o.price)
        const v = num(o.volume) ?? num(o.qty) ?? num(o.quantity)
        const amount = stored ?? (p !== null && v !== null ? p * v : null)
        return amount === null ? '—' : `¥${fmtNum(amount)}`
      },
    },
    { title: '方向', key: 'direction', width: 80, render: (_, o) => dash(o.side ?? o.direction) },
    {
      // 环境单独占一列意义不大，收成状态列的小字副文本；盘后对账标签、
      // 拒单/拦截原因也挂在这一列，避免新增盘后才有值的空列。
      title: '状态',
      key: 'status',
      width: 150,
      render: (_, o) => {
        const env = o.env ?? o.account_type ?? o.mode
        const badge = reconBadge(o)
        const reject = String(o.reject_reason || '').trim()
        const block = String(o.limit_block_reason || '').trim()
        const reconHint = badge
          ? [
              `18:00 盘后对账：${badge.text.slice(3)}`,
              block ? `拦截原因：${block}` : '',
              o.reconciled_at ? `回写时间：${fmtTime(o.reconciled_at)}` : '',
            ].filter(Boolean).join(' · ')
          : ''
        return (
          <Space direction="vertical" size={0}>
            <Space size={4} wrap>
              <Tooltip title={reject ? `拒单原因：${reject}` : undefined}>
                <Tag>{dash(o.status)}</Tag>
              </Tooltip>
              {badge && <Tooltip title={reconHint}><Tag color={badge.color}>{badge.text}</Tag></Tooltip>}
            </Space>
            {env != null && env !== '' && <Text type="secondary" style={{ fontSize: 12 }}>{dash(env)}</Text>}
            {!badge && block && <Text type="secondary" style={{ fontSize: 12 }} ellipsis>{block}</Text>}
          </Space>
        )
      },
    },
    { title: '订单生成时间', key: 'created_at', width: 175, render: (_, o) => <Text type="secondary">{fmtTime(o.created_at)}</Text> },
    {
      // 交易日/代码/权重在筛选条件和展开行的 Descriptions 里都有，
      // 主表只留对照结论 + 跳影子账的入口，避免同一串信息出现三次。
      title: '影子账对照',
      key: 'shadow',
      width: 140,
      render: (_, o) => {
        const ref = asRecord(o.shadow_ref) as unknown as ShadowRef
        const badge = SHADOW_MATCH[ref.match || 'none'] ?? SHADOW_MATCH.none
        const date = ref.trade_date || String(o.trade_date || '')
        return (
          <Space direction="vertical" size={0}>
            <Tooltip title={badge.hint}><Tag color={badge.color}>{badge.text}</Tag></Tooltip>
            {ref.match === 'matched' && date && (
              <Button
                type="link"
                size="small"
                style={{ padding: 0, height: 'auto' }}
                onClick={() => navigate(`/trade/shadow?trade_date=${encodeURIComponent(date)}&code=${encodeURIComponent(String(ref.code || ''))}`)}
              >
                查看影子账
              </Button>
            )}
          </Space>
        )
      },
    },

    {
      title: '委托台账',
      key: 'commission_all',
      width: 120,
      render: (_, o) => (
        <ViewAllCell
          count={asArray(o.commissions).length}
          label="共"
          onClick={() => openDetail('commissions', o)}
        />
      ),
    },
    {
      title: '成交台账',
      key: 'fill_all',
      width: 120,
      render: (_, o) => (
        <ViewAllCell
          count={asArray(o.fills).length}
          label="共"
          onClick={() => openDetail('fills', o)}
        />
      ),
    },
  ]

  return (
    <div className="page-stack">
      <div className="page-hero">
        <div>
          <Text type="secondary" className="page-kicker">
            交易
          </Text>
          <Title level={2} style={{ margin: '4px 0 8px' }}>
            订单
          </Title>
          <Paragraph type="secondary" style={{ marginBottom: 0 }}>
            查看委托与成交；下方可手动触发今日目标仓下单。
          </Paragraph>
        </div>
        <Button type="primary" icon={<ReloadOutlined />} onClick={() => void load()} loading={loading}>
          查询
        </Button>
      </div>

      {error && <Alert type="error" showIcon closable title={error} onClose={() => setError('')} />}

      <Card className="panel-card" title="手动下单">
        <Paragraph type="secondary" style={{ marginTop: 0 }}>
          按自然日「今天」的目标持仓通过 QMT 桥发出真实委托（当前账户为模拟盘）。点一下会先弹确认，提交后这里会显示进度和结果。
        </Paragraph>
        <Popconfirm
          title="确认对今日目标仓位下单？"
          description="会通过 QMT 桥发出真实委托（模拟盘账户）。"
          okText="确认下单"
          cancelText="取消"
          onConfirm={() => void runExecuteOrders()}
        >
          <Button type="primary" danger icon={<PlayCircleOutlined />} loading={execBusy}>
            立即下单（今日目标仓）
          </Button>
        </Popconfirm>

        {execJob && (
          <div style={{ marginTop: 16 }}>
            <Space wrap>
              <Tag color={execJobTagColor(execJob.status)}>任务 {execJob.status}</Tag>
              {(() => {
                const execResult = (execJob.result as { execution?: { status?: string } } | undefined)
                  ?.execution
                return execResult?.status ? (
                  <Tag color={execStatusTagColor(execResult.status)}>执行 {execResult.status}</Tag>
                ) : null
              })()}
              <Text type="secondary">job {execJob.id}</Text>
              <Text type="secondary">{formatDateTime(execJob.finished_at || execJob.created_at)}</Text>
            </Space>
            <div style={{ marginTop: 4 }}>
              <Text type={execJob.status === 'error' ? 'danger' : undefined}>
                {execJob.message || (execJob.status === 'running' ? '执行中…' : '—')}
              </Text>
            </div>
            {logFileOf(execJob) && (
              <div style={{ marginTop: 4 }}>
                <Text type="secondary">完整日志文件：</Text>
                <Text code copyable style={{ fontSize: 12 }}>
                  {logFileOf(execJob)}
                </Text>
              </div>
            )}
            {execJob.logs?.length ? (
              <Collapse
                size="small"
                style={{ marginTop: 8 }}
                items={[
                  {
                    key: 'logs',
                    label: logsLabel(execJob.logs.length),
                    children: (
                      <pre className="mono job-pre">{execJob.logs.slice(-LOG_PREVIEW_LINES).join('\n')}</pre>
                    ),
                  },
                ]}
              />
            ) : null}
            {execJob.result != null && (
              <Collapse
                size="small"
                style={{ marginTop: 8 }}
                items={[
                  {
                    key: 'result',
                    label: '执行结果详情',
                    children: (
                      <pre className="mono job-pre">{JSON.stringify(execJob.result, null, 2)}</pre>
                    ),
                  },
                ]}
              />
            )}
          </div>
        )}
      </Card>

      <Card className="panel-card" title="订单列表">
        <Form layout="inline" style={{ marginBottom: 16 }} onFinish={() => void load()}>
          <Form.Item label="快捷筛选">
            <Segmented
              value={quick}
              onChange={(v) => applyQuick(v as 'all' | 'today')}
              options={[
                { label: '全部', value: 'all' },
                { label: '今日订单', value: 'today' },
              ]}
            />
          </Form.Item>
          <Form.Item>
            <Input
              allowClear
              prefix={<SearchOutlined />}
              placeholder="代码"
              value={code}
              onChange={(e) => setCode(e.target.value)}
              style={{ width: 140 }}
            />
          </Form.Item>
          <Form.Item label="日期">
            <DatePicker
              allowClear
              value={tradeDate ? dayjs(tradeDate) : null}
              onChange={(d) => {
                const day = d ? d.format('YYYY-MM-DD') : ''
                setTradeDate(day)
                setQuick(day && day === shanghaiToday() ? 'today' : 'all')
              }}
              placeholder="交易日"
              style={{ width: 150 }}
            />
          </Form.Item>
          <Form.Item>
            <Space>
              <Button htmlType="submit" type="primary" loading={loading}>
                筛选
              </Button>
            </Space>
          </Form.Item>
        </Form>
        <Table
          rowKey="id"
          loading={loading}
          columns={columns}
          dataSource={items}
          // 列宽合计：order_id 168 + 标的 130 + 数量 100 + 价格 100 + 总金额 130
          // + 方向 80 + 状态 150 + 影子账对照 140 + 订单生成时间 175
          // + 委托台账 120 + 成交台账 120 = 1413。
          // 横向滚动即可，各列都不固定。
          scroll={{ x: 1413 }}
          expandable={{
            expandedRowRender: (o) => (
              <OrderDetail
                record={o}
                related={relatedOrdersOf(o, items)}
                onViewAll={(kind) => openDetail(kind, o)}
              />
            ),
            rowExpandable: (o) =>
              relatedOrdersOf(o, items).length > 1 ||
              asArray(o.commissions).length > 0 ||
              asArray(o.fills).length > 0,
          }}
          pagination={{ pageSize: 20, hideOnSinglePage: true }}
          locale={{ emptyText: '暂无成交/委托' }}
        />
      </Card>

      <PerformanceCard />

      <ReconciliationCard />

      <DetailDrawer view={detailView} items={items} onClose={() => setDetailView(null)} />
    </div>
  )
}
