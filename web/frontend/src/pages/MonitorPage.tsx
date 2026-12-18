import { useCallback, useEffect, useMemo, useState } from 'react'
import {
  Alert,
  Button,
  Card,
  Col,
  Divider,
  Drawer,
  Empty,
  Modal,
  Row,
  Space,
  Statistic,
  Table,
  Tabs,
  Tag,
  Typography,
  message,
} from 'antd'
import { AlertOutlined, ReloadOutlined, RobotOutlined } from '@ant-design/icons'
import type { ColumnsType } from 'antd/es/table'
import {
  Bar,
  BarChart,
  CartesianGrid,
  Legend,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts'
import { api, type MonitorEvent, type MonitorOverview } from '../api'
import { formatDateTime } from '../datetime'

const { Title, Paragraph, Text } = Typography

const STATUS_COLOR: Record<string, string> = {
  ok: 'success',
  error: 'error',
  skipped: 'warning',
}

const STATUS_LABEL: Record<string, string> = {
  ok: '成功',
  error: '失败',
  skipped: '跳过',
}

function sourceLabel(source: string, labels: Record<string, string>) {
  return labels[source] || source || '—'
}

const RISK_COLOR: Record<string, string> = {
  none: 'success',
  low: 'processing',
  medium: 'warning',
  high: 'error',
}

const RISK_LABEL: Record<string, string> = {
  none: '正常',
  low: '轻微',
  medium: '中等',
  high: '严重',
}

function analysisOf(row: MonitorEvent) {
  const analysis = row.detail?.analysis
  return analysis && typeof analysis === 'object' ? analysis : null
}

function resultPreview(row: MonitorEvent) {
  const analysis = analysisOf(row)
  if (row.kind === 'ai' && analysis) {
    return analysis.summary || row.summary || '—'
  }
  if (row.kind === 'wecom') {
    const text = (row.detail?.content || row.summary || '').replace(/\s+/g, ' ').trim()
    return text || '—'
  }
  return row.detail?.error || row.summary || '—'
}

function EventDetail({ event, source }: { event: MonitorEvent; source: string }) {
  const analysis = analysisOf(event)
  const issues = Array.isArray(analysis?.issues) ? analysis.issues.map(String) : []
  const risk = analysis?.risk_level || ''
  return (
    <>
      <div className="kv-row">
        <Text type="secondary">来源</Text>
        <Text>{source}</Text>
      </div>
      <div className="kv-row">
        <Text type="secondary">时间</Text>
        <Text code>{formatDateTime(event.created_at)}</Text>
      </div>
      {risk && (
        <div className="kv-row">
          <Text type="secondary">风险</Text>
          <Tag color={RISK_COLOR[risk] || 'default'}>{RISK_LABEL[risk] || risk}</Tag>
        </div>
      )}
      <Divider style={{ margin: '12px 0' }} />
      <Text strong>运行结果</Text>
      <Paragraph style={{ marginTop: 8, marginBottom: 8 }}>
        {analysis?.summary || event.summary || '—'}
      </Paragraph>
      {issues.length > 0 && (
        <>
          <Text strong>问题</Text>
          <ul style={{ margin: '8px 0', paddingLeft: 20 }}>
            {issues.map((issue) => (
              <li key={issue}>{issue}</li>
            ))}
          </ul>
        </>
      )}
      {analysis?.recommendation && (
        <>
          <Text strong>建议</Text>
          <Paragraph style={{ marginTop: 8 }}>{analysis.recommendation}</Paragraph>
        </>
      )}
      {event.detail?.error && <Alert type="warning" showIcon title={event.detail.error} />}
      {event.kind === 'wecom' && event.detail?.content && (
        <>
          <Divider style={{ margin: '12px 0' }} />
          <Text strong>企微正文</Text>
          <pre className="mono job-pre" style={{ marginTop: 8 }}>
            {event.detail.content}
          </pre>
        </>
      )}
      {event.detail?.prompt_preview && (
        <>
          <Divider style={{ margin: '12px 0' }} />
          <Text strong>送给模型的材料</Text>
          <Text type="secondary" style={{ marginLeft: 8 }}>
            {event.detail.model ? `${event.detail.model} · ` : ''}
            {event.detail.elapsed_ms != null ? `${event.detail.elapsed_ms} ms · ` : ''}
            {event.detail.prompt_chars != null ? `${event.detail.prompt_chars} 字` : ''}
          </Text>
          <pre className="mono job-pre" style={{ marginTop: 8 }}>
            {event.detail.prompt_preview}
          </pre>
        </>
      )}
    </>
  )
}

export default function MonitorPage() {
  const [overview, setOverview] = useState<MonitorOverview | null>(null)
  const [events, setEvents] = useState<MonitorEvent[]>([])
  const [kind, setKind] = useState<'ai' | 'wecom'>('ai')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState('')
  const [active, setActive] = useState<MonitorEvent | null>(null)

  async function runScript(
    script: 'premarket_review' | 'premarket_scheduler',
    action: string,
    key: string,
  ) {
    setBusy(key)
    setError('')
    try {
      const res = await api.monitorRun(script, action)
      if (res.accepted === false) {
        message.warning(res.message || '未提交')
      } else {
        message.success(res.job_id ? `${res.message || '已提交'} · ${res.job_id}` : res.message || '已提交')
      }
      await refresh()
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy('')
    }
  }

  function confirmRun(
    title: string,
    content: string,
    script: 'premarket_review' | 'premarket_scheduler',
    action: string,
    key: string,
  ) {
    Modal.confirm({
      title,
      content,
      okText: '开始',
      cancelText: '取消',
      onOk: () => runScript(script, action, key),
    })
  }

  const refresh = useCallback(async () => {
    try {
      setError('')
      const [ov, ev] = await Promise.all([api.monitorOverview(), api.monitorEvents()])
      setOverview(ov)
      setEvents(ev.items)
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    }
  }, [])

  useEffect(() => {
    void refresh()
    const t = setInterval(() => void refresh(), 15000)
    return () => clearInterval(t)
  }, [refresh])

  const labels = overview?.source_labels || {}
  const rows = useMemo(() => events.filter((e) => e.kind === kind), [events, kind])
  const counts = overview?.counts

  const columns: ColumnsType<MonitorEvent> = [
    {
      title: '状态',
      width: 88,
      render: (_, row) => (
        <Tag color={STATUS_COLOR[row.status] || 'default'}>{STATUS_LABEL[row.status] || row.status}</Tag>
      ),
    },
    {
      title: '来源',
      width: 110,
      render: (_, row) => sourceLabel(row.source, labels),
    },
    {
      title: '运行结果',
      ellipsis: true,
      render: (_, row) => {
        const analysis = analysisOf(row)
        const risk = analysis?.risk_level || ''
        return (
          <Space size={6} style={{ maxWidth: '100%' }}>
            {risk && <Tag color={RISK_COLOR[risk] || 'default'}>{RISK_LABEL[risk] || risk}</Tag>}
            <Text ellipsis style={{ maxWidth: 420 }}>
              {resultPreview(row)}
            </Text>
          </Space>
        )
      },
    },
    {
      title: '时间',
      width: 168,
      render: (_, row) => <Text type="secondary">{formatDateTime(row.created_at)}</Text>,
    },
    {
      title: '操作',
      width: 88,
      fixed: 'right',
      render: (_, row) => (
        <Button size="small" onClick={() => setActive(row)}>
          详情
        </Button>
      ),
    },
  ]

  return (
    <div className="page-stack">
      <div className="page-hero">
        <div>
          <Text type="secondary" className="page-kicker">
            监控
          </Text>
          <Title level={2} style={{ margin: '4px 0 8px' }}>
            监控与告警
          </Title>
          <Paragraph type="secondary" style={{ marginBottom: 0 }}>
            记录盘前 AI 体检和实时告警：每次模型调用、每条企微消息（含跳过和失败）。
          </Paragraph>
        </div>
        <Button icon={<ReloadOutlined />} onClick={() => void refresh()}>
          刷新
        </Button>
      </div>

      {error && <Alert type="error" showIcon closable title={error} onClose={() => setError('')} />}

      <Row gutter={[12, 12]}>
        <Col xs={24} sm={12} lg={6}>
          <Card className="stat-card">
            <Statistic title="AI 成功" value={counts?.ai_ok ?? 0} prefix={<RobotOutlined />} />
            <Text type="secondary" style={{ fontSize: 12 }}>
              跳过 {counts?.ai_skipped ?? 0} · 失败 {counts?.ai_error ?? 0}
            </Text>
          </Card>
        </Col>
        <Col xs={24} sm={12} lg={6}>
          <Card className="stat-card">
            <Statistic title="企微已发送" value={counts?.wecom_ok ?? 0} prefix={<AlertOutlined />} />
            <Text type="secondary" style={{ fontSize: 12 }}>
              跳过 {counts?.wecom_skipped ?? 0} · 失败 {counts?.wecom_error ?? 0}
            </Text>
          </Card>
        </Col>
        <Col xs={24} sm={12} lg={6}>
          <Card className="stat-card">
            <Statistic title="模型" value={overview?.llm_configured ? overview.llm_model || '已配置' : '未配置'} />
            <Text type="secondary" style={{ fontSize: 12 }}>
              {overview?.llm_configured ? 'DASHSCOPE 已配置' : '未配置 DASHSCOPE_API_KEY'}
            </Text>
          </Card>
        </Col>
        <Col xs={24} sm={12} lg={6}>
          <Card className="stat-card">
            <Statistic title="企微" value={overview?.wecom_configured ? '已配置' : '未配置'} />
            <Text type="secondary" style={{ fontSize: 12 }}>
              盘前 {overview?.scheduler?.schedule || '—'} · 下次 {overview?.scheduler?.next_run || '—'}
            </Text>
          </Card>
        </Col>
      </Row>

      <Card className="panel-card" title="脚本试跑">
        <Paragraph type="secondary" style={{ marginTop: 0 }}>
          对应 <Text code>zstock/monitor_management/script</Text> 里的两个脚本。试跑在后台执行，结果记到下方事件。
        </Paragraph>
        <Row gutter={[16, 16]}>
          <Col xs={24} lg={12}>
            <Text strong>premarket_review.py</Text>
            <Paragraph type="secondary" style={{ margin: '4px 0 8px' }}>
              读取当天影子账与策略摘要；规则引擎 + 系统健康（web/QMT、交易定时任务）；前一天夜跑日志仅取最后一次「每晚流水线结束
              ok=True」之后的 ERROR/WARNING；财经快讯。完整试跑会调 AI，分析成功即推送企微（--no-push 可关）。
            </Paragraph>
            <Space wrap>
              <Button
                type="primary"
                disabled={!!busy}
                loading={busy === 'review-run'}
                onClick={() =>
                  confirmRun(
                    '完整试跑盘前体检？',
                    '会调用 AI；规则引擎先产出 risk_floor。分析成功会向企微发一条全量摘要（非按风险阈值过滤）。',
                    'premarket_review',
                    'run',
                    'review-run',
                  )
                }
              >
                完整试跑
              </Button>
              <Button
                disabled={!!busy}
                loading={busy === 'review-no-push'}
                onClick={() =>
                  confirmRun(
                    '试跑体检（不发企微）？',
                    '会调用 AI，只写本地报告和事件，不发企微。对应 --no-push。',
                    'premarket_review',
                    'no_push',
                    'review-no-push',
                  )
                }
              >
                不发企微
              </Button>
              <Button
                disabled={!!busy}
                loading={busy === 'review-no-llm'}
                onClick={() => void runScript('premarket_review', 'no_llm', 'review-no-llm')}
              >
                不调 AI
              </Button>
            </Space>
          </Col>
          <Col xs={24} lg={12}>
            <Text strong>premarket_scheduler.py</Text>
            <Paragraph type="secondary" style={{ margin: '4px 0 8px' }}>
              每天 {overview?.scheduler?.schedule || '08:30'} 的调度器。立即跑走和定时相同的路径（完整体检）。
              当前{' '}
              {overview?.scheduler?.enabled === false
                ? '已禁用'
                : overview?.scheduler?.enabled
                  ? '已启用'
                  : '—'}
              。
            </Paragraph>
            <Space wrap>
              <Button
                disabled={!!busy}
                loading={busy === 'sched-run'}
                onClick={() =>
                  confirmRun(
                    '立即跑一次调度？',
                    '与到点自动执行相同：完整体检，风险够高会发企微。',
                    'premarket_scheduler',
                    'run',
                    'sched-run',
                  )
                }
              >
                立即跑一次
              </Button>
              <Button
                disabled={!!busy}
                loading={busy === 'sched-on'}
                onClick={() => void runScript('premarket_scheduler', 'enable', 'sched-on')}
              >
                启用
              </Button>
              <Button
                disabled={!!busy}
                loading={busy === 'sched-off'}
                onClick={() => void runScript('premarket_scheduler', 'disable', 'sched-off')}
              >
                禁用
              </Button>
            </Space>
          </Col>
        </Row>
      </Card>

      <Card className="panel-card" title="近 14 日触发">
        {(overview?.daily || []).some((d) => d.ai || d.wecom) ? (
          <div className="chart-wrap" style={{ height: 240 }}>
            <ResponsiveContainer width="100%" height="100%">
              <BarChart data={overview?.daily || []} margin={{ top: 8, right: 8, left: 0, bottom: 0 }}>
                <CartesianGrid stroke="#e2e8f0" strokeDasharray="3 3" vertical={false} />
                <XAxis dataKey="date" tick={{ fill: '#64748b', fontSize: 11 }} axisLine={false} tickLine={false} />
                <YAxis allowDecimals={false} tick={{ fill: '#64748b', fontSize: 11 }} axisLine={false} tickLine={false} width={32} />
                <Tooltip />
                <Legend />
                <Bar dataKey="ai" name="AI" fill="#1677ff" radius={[3, 3, 0, 0]} />
                <Bar dataKey="wecom" name="企微" fill="#13a37f" radius={[3, 3, 0, 0]} />
              </BarChart>
            </ResponsiveContainer>
          </div>
        ) : (
          <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="还没有监控事件。盘前体检或实时告警触发后会出现在这里。" />
        )}
      </Card>

      <Card className="panel-card" title="事件记录">
        <Tabs
          activeKey={kind}
          onChange={(key) => setKind(key as 'ai' | 'wecom')}
          items={[
            { key: 'ai', label: `AI 触发 (${events.filter((e) => e.kind === 'ai').length})` },
            { key: 'wecom', label: `企微消息 (${events.filter((e) => e.kind === 'wecom').length})` },
          ]}
        />
        <Table
          size="small"
          rowKey="id"
          columns={columns}
          dataSource={rows}
          scroll={{ x: 860 }}
          pagination={{ pageSize: 12, showSizeChanger: false }}
          locale={{ emptyText: kind === 'ai' ? '暂无 AI 触发' : '暂无企微消息' }}
        />
      </Card>

      <Drawer
        title={
          active ? (
            <Space>
              <Text strong>{active.kind === 'ai' ? 'AI 触发' : '企微消息'}</Text>
              <Tag color={STATUS_COLOR[active.status] || 'default'}>{STATUS_LABEL[active.status] || active.status}</Tag>
            </Space>
          ) : (
            '详情'
          )
        }
        open={!!active}
        onClose={() => setActive(null)}
        size={640}
      >
        {active && (
          <EventDetail event={active} source={sourceLabel(active.source, labels)} />
        )}
      </Drawer>
    </div>
  )
}
