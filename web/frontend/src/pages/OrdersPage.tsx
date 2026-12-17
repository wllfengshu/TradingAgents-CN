import { useEffect, useRef, useState } from 'react'
import {
  Alert,
  Button,
  Card,
  Collapse,
  DatePicker,
  Form,
  Input,
  Popconfirm,
  Space,
  Table,
  Tag,
  Typography,
  message,
} from 'antd'
import { PlayCircleOutlined, ReloadOutlined, SearchOutlined } from '@ant-design/icons'
import type { ColumnsType } from 'antd/es/table'
import dayjs from 'dayjs'
import { formatDateTime } from '../datetime'
import { api, type JobInfo, type OrderRow } from '../api'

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

// execute_orders / run_order_session 在 signal_service.py 里把日志文件的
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

function orderDisplayCode(o: OrderRow): string {
  const raw = String(o.stock_code ?? o.code ?? o.broker_code ?? o.symbol ?? '')
  const digits = raw.replace(/^\D+|\.\w+$/g, '').replace(/\D/g, '')
  if (digits.length <= 6 && digits.length > 0) return digits.padStart(6, '0')
  return raw.trim()
}

function orderDisplayName(o: OrderRow): string {
  const name = String(o.stock_name ?? o.name ?? '').trim()
  if (!name) return ''
  const code = orderDisplayCode(o)
  // 后端解析成功时多为中文名或带空格的 ETF 全称
  if (/[一-鿿]/.test(name) || (name !== code && name.length > code.length)) return name
  return ''
}

export default function OrdersPage() {
  const [items, setItems] = useState<OrderRow[]>([])
  const [code, setCode] = useState('')
  const [status, setStatus] = useState('')
  const [env, setEnv] = useState('')
  const [tradeDate, setTradeDate] = useState('')
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(false)

  const [execJob, setExecJob] = useState<JobInfo | null>(null)
  const [execBusy, setExecBusy] = useState(false)
  const pollRef = useRef<ReturnType<typeof setInterval> | null>(null)

  // 全天 run_session：会一直跑到 14:50/15:00 才完成，用独立的 job 状态和
  // 独立的轮询定时器，不跟上面 execJob 混用——两个任务可能前后都触发过，
  // 混用会导致后触发的覆盖前一个还没看完的状态。
  const [sessionJob, setSessionJob] = useState<JobInfo | null>(null)
  const [sessionBusy, setSessionBusy] = useState(false)
  const sessionPollRef = useRef<ReturnType<typeof setInterval> | null>(null)

  async function load() {
    setLoading(true)
    try {
      setError('')
      const res = await api.listOrders({
        code: code || undefined,
        status: status || undefined,
        env: env || undefined,
        trade_date: tradeDate || undefined,
      })
      setItems(res.items)
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setLoading(false)
    }
  }

  function stopPolling() {
    if (pollRef.current) {
      clearInterval(pollRef.current)
      pollRef.current = null
    }
  }

  function stopSessionPolling() {
    if (sessionPollRef.current) {
      clearInterval(sessionPollRef.current)
      sessionPollRef.current = null
    }
  }

  // 两个按钮（立即下单 / 全天下单+风控）共用这一套"盯住一个 job 直到终态"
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
    resultKey: 'execution' | 'session',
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

  async function runOrderSession() {
    stopSessionPolling()
    setSessionBusy(true)
    setSessionJob(null)
    try {
      const res = await api.runOrderSession({})
      message.info(`已提交全天下单+风控任务 · job ${res.job_id}（会跑到今天收盘前后）`)
      // 这个任务要阻塞到 14:50/15:00 才会结束，轮询间隔拉长到 15s，
      // 不用 1.5s 那种适合"几秒钟就返回"的任务的节奏去压后端。
      attachJob(res.job_id, setSessionJob, setSessionBusy, sessionPollRef, 'session', '全天下单+风控', 15000, false)
    } catch (e) {
      setSessionBusy(false)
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
      const lastSession = latestOf('order_run_session')
      if (lastExec) {
        attachJob(lastExec.id, setExecJob, setExecBusy, pollRef, 'execution', '下单', 1500, true)
      }
      if (lastSession) {
        attachJob(lastSession.id, setSessionJob, setSessionBusy, sessionPollRef, 'session', '全天下单+风控', 15000, true)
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
      stopSessionPolling()
    }
  }, [])

  const columns: ColumnsType<OrderRow> = [
    {
      title: 'order_id',
      ellipsis: true,
      render: (_, o) => <Text code>{String(o.order_id ?? o.id)}</Text>,
    },
    {
      title: '代码',
      width: 110,
      render: (_, o) => <Text code>{String(o.stock_code ?? o.code ?? o.broker_code ?? '')}</Text>,
    },
    {
      title: '名称',
      ellipsis: true,
      render: (_, o) => {
        const name = String(o.stock_name ?? o.name ?? '').trim()
        const code = String(o.stock_code ?? o.code ?? '')
        return name && name !== code ? name : <Text type="secondary">—</Text>
      },
    },
    {
      title: '方向',
      width: 80,
      render: (_, o) => String(o.side ?? o.direction ?? ''),
    },
    {
      title: '数量',
      width: 90,
      render: (_, o) => String(o.qty ?? o.volume ?? o.quantity ?? ''),
    },
    {
      title: '委托价格',
      width: 100,
      render: (_, o) => {
        const price = Number(o.price ?? o.filled_price ?? NaN)
        return Number.isFinite(price) ? price.toFixed(3) : '—'
      },
    },
    {
      title: '委托金额',
      width: 120,
      render: (_, o) => {
        const price = Number(o.price ?? o.filled_price ?? NaN)
        const volume = Number(o.volume ?? o.qty ?? o.quantity ?? NaN)
        if (!Number.isFinite(price) || !Number.isFinite(volume)) return '—'
        return (price * volume).toLocaleString('zh-CN', { maximumFractionDigits: 2 })
      },
    },
    {
      title: '状态',
      width: 100,
      render: (_, o) => <Tag>{String(o.status ?? '—')}</Tag>,
    },
    {
      title: '环境',
      width: 100,
      render: (_, o) => String(o.env ?? o.account_type ?? o.mode ?? '—'),
    },
    {
      title: '时间',
      width: 180,
      render: (_, o) => (
        <Text type="secondary">
          {formatDateTime(String(o.created_at ?? o.trade_date ?? o.updated_at ?? ''))}
        </Text>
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

      <Alert
        type="info"
        showIcon
        style={{ marginBottom: 16 }}
        title="目标仓与影子账"
        description={
          <>
            夜跑（20:00）按最新行情算策略，写入{' '}
            <Text code>shadow/&#123;下一工作日&#125;.json</Text>；当天盘前/早盘/盘中读{' '}
            <Text code>shadow/&#123;今天&#125;.json</Text>（即「今天」要执行的那份影子账）。定时{' '}
            <Text strong>9:25 早盘任务</Text>{' '}
            是推荐的主链路。本页「立即下单 / 全天下单」与 09:25 早盘相同，只读当天影子文件下单，缺文件时请先完成夜跑。
          </>
        }
      />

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
                defaultActiveKey={execJob.status === 'error' ? ['logs'] : undefined}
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

      <Card className="panel-card" title="全天下单 + 日内风控">
        <Paragraph type="secondary" style={{ marginTop: 0 }}>
          开盘按时段策略下单，之后每 5 分钟做浮盈保护，14:00 把未成交委托按最新价重挂，
          14:50 撤光剩余未成交并把当天被风控卖掉的买回来——一次点击覆盖到收盘前后，
          不用再分别点开盘和尾盘。会阻塞到 14:50/15:00 左右才返回，建议在 9:25-9:30
          左右点一次。
        </Paragraph>
        <Popconfirm
          title="确认启动今天的全天下单+风控？"
          description="会通过 QMT 桥发出真实委托（模拟盘账户），并一直跑到收盘前后。"
          okText="确认启动"
          cancelText="取消"
          onConfirm={() => void runOrderSession()}
        >
          <Button type="primary" danger icon={<PlayCircleOutlined />} loading={sessionBusy}>
            启动全天下单+风控
          </Button>
        </Popconfirm>

        {sessionJob && (
          <div style={{ marginTop: 16 }}>
            <Space wrap>
              <Tag color={execJobTagColor(sessionJob.status)}>任务 {sessionJob.status}</Tag>
              {(() => {
                const sessionResult = (sessionJob.result as { session?: { status?: string } } | undefined)
                  ?.session
                return sessionResult?.status ? (
                  <Tag color={execStatusTagColor(sessionResult.status)}>执行 {sessionResult.status}</Tag>
                ) : null
              })()}
              <Text type="secondary">job {sessionJob.id}</Text>
              <Text type="secondary">{formatDateTime(sessionJob.finished_at || sessionJob.created_at)}</Text>
            </Space>
            <div style={{ marginTop: 4 }}>
              <Text type={sessionJob.status === 'error' ? 'danger' : undefined}>
                {sessionJob.message || (sessionJob.status === 'running' ? '执行中…（会持续到收盘前后）' : '—')}
              </Text>
            </div>
            {logFileOf(sessionJob) && (
              <div style={{ marginTop: 4 }}>
                <Text type="secondary">完整日志文件：</Text>
                <Text code copyable style={{ fontSize: 12 }}>
                  {logFileOf(sessionJob)}
                </Text>
              </div>
            )}
            {sessionJob.logs?.length ? (
              <Collapse
                size="small"
                style={{ marginTop: 8 }}
                defaultActiveKey={sessionJob.status === 'error' ? ['logs'] : undefined}
                items={[
                  {
                    key: 'logs',
                    label: logsLabel(sessionJob.logs.length),
                    children: (
                      <pre className="mono job-pre">{sessionJob.logs.slice(-LOG_PREVIEW_LINES).join('\n')}</pre>
                    ),
                  },
                ]}
              />
            ) : null}
            {sessionJob.result != null && (
              <Collapse
                size="small"
                style={{ marginTop: 8 }}
                items={[
                  {
                    key: 'result',
                    label: '执行结果详情',
                    children: (
                      <pre className="mono job-pre">{JSON.stringify(sessionJob.result, null, 2)}</pre>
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
          <Form.Item>
            <Input
              allowClear
              placeholder="状态"
              value={status}
              onChange={(e) => setStatus(e.target.value)}
              style={{ width: 120 }}
            />
          </Form.Item>
          <Form.Item>
            <Input
              allowClear
              placeholder="环境"
              value={env}
              onChange={(e) => setEnv(e.target.value)}
              style={{ width: 120 }}
            />
          </Form.Item>
          <Form.Item label="日期">
            <DatePicker
              allowClear
              value={tradeDate ? dayjs(tradeDate) : null}
              onChange={(d) => setTradeDate(d ? d.format('YYYY-MM-DD') : '')}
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
          pagination={{ pageSize: 20, hideOnSinglePage: true }}
          locale={{ emptyText: '暂无成交/委托' }}
        />
      </Card>
    </div>
  )
}
