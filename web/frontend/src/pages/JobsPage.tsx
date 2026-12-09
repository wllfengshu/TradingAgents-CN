import { useCallback, useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import {
  Alert,
  Badge,
  Button,
  Card,
  Col,
  Collapse,
  Divider,
  Drawer,
  Row,
  Space,
  Statistic,
  Table,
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
import {
  api,
  type FactorEvalDoc,
  type FactorEvalSummary,
  type JobInfo,
  type NightlyStatus,
} from '../api'
import { formatDateTime } from '../datetime'

const { Title, Paragraph, Text } = Typography

function fmtCell(v: unknown) {
  if (v == null) return '—'
  if (typeof v === 'number') return Number.isFinite(v) ? v.toFixed(4) : '—'
  return String(v)
}

function jobTagColor(status: string) {
  if (status === 'error') return 'error'
  if (status === 'ok' || status === 'done') return 'success'
  if (status === 'running' || status === 'queued') return 'processing'
  return 'default'
}

export default function JobsPage() {
  const [nightly, setNightly] = useState<NightlyStatus | null>(null)
  const [jobs, setJobs] = useState<JobInfo[]>([])
  const [evals, setEvals] = useState<FactorEvalSummary[]>([])
  const [evalDetail, setEvalDetail] = useState<FactorEvalDoc | null>(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState('')

  const refresh = useCallback(async () => {
    try {
      setError('')
      const [n, j, e] = await Promise.all([
        api.nightlyStatus(),
        api.listJobs(),
        api.listFactorEvals().catch(() => ({ items: [] as FactorEvalSummary[] })),
      ])
      setNightly(n)
      setJobs(j.items)
      setEvals(e.items)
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
      await api.nightlyAction(action)
      message.success(`夜跑：${action}`)
      await refresh()
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy('')
    }
  }

  async function trigger(action: string, extra?: Record<string, string | number | boolean>) {
    setBusy(action)
    try {
      const res = await api.triggerData(action, extra)
      message.success(`已提交 ${action} · job ${res.job_id}`)
      await refresh()
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy('')
    }
  }

  const running = jobs.filter((j) => j.status === 'queued' || j.status === 'running').length
  const failed = jobs.filter((j) => j.status === 'error').length
  const nightlyOk = nightly?.status && !/disabled|error|fail/i.test(String(nightly.status))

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
        <Button
          size="small"
          loading={busy === 'eval'}
          onClick={() => void openEval(ev.id)}
        >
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
            管理夜跑调度，触发同步、因子预计算与研究脚本。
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
            <Statistic
              title="夜跑状态"
              value={nightly?.status || '—'}
              prefix={<Badge status={nightlyOk ? 'success' : 'warning'} />}
              styles={{ content: { fontSize: 22 } }}
            />
            <Text type="secondary" style={{ fontSize: 12 }}>
              下次 {nightly?.next_run || '—'}
            </Text>
          </Card>
        </Col>
        <Col xs={24} sm={8}>
          <Card className="stat-card">
            <Statistic title="进行中" value={running} />
            <Text type="secondary" style={{ fontSize: 12 }}>
              queued / running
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

      <Row gutter={[12, 12]}>
        <Col xs={24} lg={12}>
          <Card
            className="panel-card"
            title={
              <Space>
                <ScheduleOutlined />
                夜跑（Python 调度）
              </Space>
            }
          >
            {[
              { k: '上次运行', v: nightly?.last_run || '—' },
              { k: '下次运行', v: nightly?.next_run || '—' },
            ].map((item) => (
              <div className="kv-row" key={item.k}>
                <Text type="secondary">{item.k}</Text>
                <Text code>{item.v}</Text>
              </div>
            ))}
            <Space wrap style={{ marginTop: 12 }}>
              <Button
                type="primary"
                icon={<PlayCircleOutlined />}
                loading={busy === 'run'}
                disabled={!!busy && busy !== 'run'}
                onClick={() => void actNightly('run')}
              >
                立即跑夜跑
              </Button>
              <Button disabled={!!busy} onClick={() => void actNightly('enable')}>
                启用
              </Button>
              <Button disabled={!!busy} onClick={() => void actNightly('disable')}>
                禁用
              </Button>
            </Space>
            <Paragraph type="secondary" style={{ marginTop: 12, marginBottom: 0, fontSize: 12 }}>
              stockdb → Mongo 日线/资金流 → 因子预计算；随 API 进程内定时。
            </Paragraph>
          </Card>
        </Col>

        <Col xs={24} lg={12}>
          <Card className="panel-card" title="行情同步">
            <Space orientation="vertical" style={{ width: '100%' }}>
              <Button block disabled={!!busy} onClick={() => void trigger('ohlcv')}>
                同步日线
              </Button>
              <Button block disabled={!!busy} onClick={() => void trigger('ohlcv_5m')}>
                同步 5 分钟
              </Button>
              <Button block disabled={!!busy} onClick={() => void trigger('ohlcv_1m')}>
                同步 1 分钟
              </Button>
              <Button block disabled={!!busy} onClick={() => void trigger('capital_flow')}>
                同步资金流
              </Button>
            </Space>
          </Card>
        </Col>
      </Row>

      <Row gutter={[12, 12]}>
        <Col xs={24} lg={12}>
          <Card className="panel-card" title="因子 / 夜跑流水线">
            <Space orientation="vertical" style={{ width: '100%' }}>
              <Button block disabled={!!busy} onClick={() => void trigger('precompute')}>
                预计算因子
              </Button>
              <Button
                block
                type="primary"
                disabled={!!busy}
                onClick={() => void trigger('nightly')}
              >
                跑完整夜跑流水线
              </Button>
            </Space>
          </Card>
        </Col>
        <Col xs={24} lg={12}>
          <Card className="panel-card" title="研究脚本">
            <Space orientation="vertical" style={{ width: '100%' }}>
              <Button
                block
                disabled={!!busy}
                onClick={() => void trigger('factor_eval', { years: String(new Date().getFullYear()) })}
              >
                因子测评（当年）
              </Button>
              <Button
                block
                disabled={!!busy}
                onClick={() =>
                  void trigger('overnight_backtest', {
                    skip_grid: true,
                    skip_precompute: false,
                    skip_eval: false,
                  })
                }
              >
                隔夜回测（跳过网格）
              </Button>
              <Button
                block
                disabled={!!busy}
                onClick={() => void trigger('style_detector', { plot: true })}
              >
                市场风格检测
              </Button>
            </Space>
            <Paragraph type="secondary" style={{ marginTop: 12, marginBottom: 0, fontSize: 12 }}>
              「因子测评（当年）」为全量；单因子请到 研究 → 因子库 行内「测评」。
            </Paragraph>
          </Card>
        </Col>
      </Row>

      <Card
        className="panel-card"
        title="因子测评结果"
        extra={
          <Button size="small" disabled={!!busy} onClick={() => void refresh()}>
            刷新结果
          </Button>
        }
      >
        <Paragraph type="secondary" style={{ marginTop: 0 }}>
          任务一开始就会出现在此表；进行中约 2.5s 刷新进度，完成后可查看明细。
        </Paragraph>
        <Table
          rowKey="id"
          size="small"
          columns={evalColumns}
          dataSource={evals}
          pagination={false}
          locale={{ emptyText: '暂无测评结果。请到 研究 → 因子库 行内「测评」提交。' }}
        />
      </Card>

      <Card className="panel-card" title="异步任务">
        <Paragraph type="secondary" style={{ marginTop: 0 }}>
          任务状态写入 zstock_jobs；测评明细见上方「因子测评结果」。
        </Paragraph>
        {jobs.length ? (
          jobs.map((j) => {
            const result = (j.result || {}) as Record<string, unknown>
            const evalId = typeof result.eval_id === 'string' ? result.eval_id : ''
            const backtestId =
              typeof result.backtest_id === 'string' ? result.backtest_id : ''
            const summary = Array.isArray(result.summary) ? result.summary : []
            const badgeStatus =
              jobTagColor(j.status) === 'processing'
                ? 'processing'
                : jobTagColor(j.status) === 'success'
                  ? 'success'
                  : jobTagColor(j.status) === 'error'
                    ? 'error'
                    : 'default'
            return (
              <div className="job-item" key={j.id}>
                <Badge status={badgeStatus} />
                <div style={{ flex: 1, minWidth: 0 }}>
                  <Space wrap>
                    <Text strong>{j.kind}</Text>
                    <Tag color={jobTagColor(j.status)}>{j.status}</Tag>
                    <Text type="secondary" code style={{ fontSize: 12 }}>
                      {j.id}
                    </Text>
                  </Space>
                  <div>
                    <Text type="secondary">{j.message || '—'}</Text>
                  </div>
                  {(evalId || backtestId) && (
                    <Space wrap style={{ marginTop: 4 }}>
                      {evalId && (
                        <Text>
                          测评 <Link to="/ops/data">zstock_factor_evals</Link>
                          <Text code style={{ marginLeft: 6 }}>
                            {evalId}
                          </Text>
                        </Text>
                      )}
                      {backtestId && (
                        <Text>
                          回测 <Link to={`/research/backtests/${backtestId}`}>{backtestId}</Link>
                        </Text>
                      )}
                    </Space>
                  )}
                  {summary.length > 0 && (
                    <pre className="mono job-pre">{JSON.stringify(summary.slice(0, 5), null, 2)}</pre>
                  )}
                  {j.logs?.length ? (
                    <Collapse
                      size="small"
                      style={{ marginTop: 6 }}
                      items={[
                        {
                          key: 'logs',
                          label: `日志 ${j.logs.length} 条`,
                          children: <pre className="mono job-pre">{j.logs.slice(-30).join('\n')}</pre>,
                        },
                      ]}
                    />
                  ) : null}
                </div>
                <Text type="secondary" style={{ fontSize: 12, whiteSpace: 'nowrap' }}>
                  {formatDateTime(j.finished_at || j.created_at)}
                </Text>
              </div>
            )
          })
        ) : (
          <Text type="secondary">暂无异步任务</Text>
        )}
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
    </div>
  )
}
