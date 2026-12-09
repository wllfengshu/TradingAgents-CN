import { useEffect, useRef, useState } from 'react'
import {
  Alert,
  Button,
  Card,
  Collapse,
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
import { api, type JobInfo, type OrderRow } from '../api'

const { Title, Paragraph, Text } = Typography

function execJobTagColor(status: string) {
  if (status === 'error') return 'error'
  if (status === 'ok') return 'success'
  if (status === 'running' || status === 'queued') return 'processing'
  return 'default'
}

export default function OrdersPage() {
  const [items, setItems] = useState<OrderRow[]>([])
  const [code, setCode] = useState('')
  const [status, setStatus] = useState('')
  const [env, setEnv] = useState('')
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(false)

  const [execJob, setExecJob] = useState<JobInfo | null>(null)
  const [execBusy, setExecBusy] = useState(false)
  const pollRef = useRef<ReturnType<typeof setInterval> | null>(null)

  async function load() {
    setLoading(true)
    try {
      setError('')
      const res = await api.listOrders({
        code: code || undefined,
        status: status || undefined,
        env: env || undefined,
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

  async function runExecuteOrders() {
    stopPolling()
    setExecBusy(true)
    setExecJob(null)
    try {
      const res = await api.executeOrders({})
      message.info(`已提交下单任务 · job ${res.job_id}`)
      pollRef.current = setInterval(async () => {
        try {
          const job = await api.getJob(res.job_id)
          setExecJob(job)
          if (job.status === 'ok' || job.status === 'error') {
            stopPolling()
            setExecBusy(false)
            if (job.status === 'ok') {
              const execResult = (job.result as { execution?: { status?: string } } | undefined)
                ?.execution
              message.success(`下单完成 · status=${execResult?.status ?? 'ok'}`)
            } else {
              message.error(`下单失败：${job.message || '未知错误'}`)
            }
            void load()
          }
        } catch (e) {
          stopPolling()
          setExecBusy(false)
          setError(e instanceof Error ? e.message : String(e))
        }
      }, 1500)
    } catch (e) {
      setExecBusy(false)
      setError(e instanceof Error ? e.message : String(e))
    }
  }

  useEffect(() => {
    void load()
    return () => stopPolling()
  }, [])

  const columns: ColumnsType<OrderRow> = [
    {
      title: 'order_id',
      ellipsis: true,
      render: (_, o) => <Text code>{String(o.order_id ?? o.id)}</Text>,
    },
    {
      title: '代码',
      width: 120,
      render: (_, o) => String(o.stock_code ?? o.code ?? o.broker_code ?? ''),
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
        <Text type="secondary">{String(o.created_at ?? o.trade_date ?? o.updated_at ?? '')}</Text>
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
          把今天的目标持仓通过 QMT 桥发出真实委托（当前账户为模拟盘）。点一下会先弹确认，提交后这里会显示进度和结果。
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
              <Tag color={execJobTagColor(execJob.status)}>{execJob.status}</Tag>
              <Text type="secondary">job {execJob.id}</Text>
              <Text type="secondary">{execJob.finished_at || execJob.created_at}</Text>
            </Space>
            <div style={{ marginTop: 4 }}>
              <Text type={execJob.status === 'error' ? 'danger' : undefined}>
                {execJob.message || (execJob.status === 'running' ? '执行中…' : '—')}
              </Text>
            </div>
            {execJob.logs?.length ? (
              <Collapse
                size="small"
                style={{ marginTop: 8 }}
                defaultActiveKey={execJob.status === 'error' ? ['logs'] : undefined}
                items={[
                  {
                    key: 'logs',
                    label: `日志 ${execJob.logs.length} 条`,
                    children: <pre className="mono job-pre">{execJob.logs.slice(-50).join('\n')}</pre>,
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

      <Card className="panel-card">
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
