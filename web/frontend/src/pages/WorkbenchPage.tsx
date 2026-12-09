import { useEffect, useMemo, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import {
  Alert,
  Badge,
  Card,
  Col,
  Row,
  Space,
  Statistic,
  Tag,
  Typography,
} from 'antd'
import {
  ApartmentOutlined,
  CloudServerOutlined,
  DatabaseOutlined,
  ExperimentOutlined,
  ScheduleOutlined,
  ShoppingCartOutlined,
} from '@ant-design/icons'
import {
  Bar,
  BarChart,
  CartesianGrid,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts'
import { api, type QuoteItem, type WorkbenchSummary } from '../api'
import { formatDateTime } from '../datetime'

const { Title, Paragraph, Text } = Typography

function fmtPct(v: number | null | undefined) {
  if (v == null || Number.isNaN(v)) return ''
  return `${v >= 0 ? '+' : ''}${v.toFixed(2)}%`
}

function fmtPrice(v: number | null | undefined, currency?: string) {
  if (v == null || Number.isNaN(v)) return '—'
  const digits = currency === 'USD' ? 2 : 2
  const body = v.toLocaleString('zh-CN', {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  })
  if (currency === 'USD') return `$${body}`
  if (currency === 'CNY/g') return `${body} 元/克`
  return body
}

function shortName(name: string) {
  return name.replace(/^zstock_/, '').replace(/_/g, ' ')
}

export default function WorkbenchPage() {
  const nav = useNavigate()
  const [data, setData] = useState<WorkbenchSummary | null>(null)
  const [error, setError] = useState('')

  useEffect(() => {
    let alive = true
    void (async () => {
      try {
        const summary = await api.workbenchSummary()
        if (!alive) return
        setData(summary)
        setError('')
      } catch (e) {
        if (!alive) return
        setError(e instanceof Error ? e.message : String(e))
      }
    })()
    return () => {
      alive = false
    }
  }, [])

  const latestBt = data?.recent_backtests?.[0]
  const timeline: { t: string; text: string; href?: string }[] = []
  if (data?.nightly?.last_run) {
    timeline.push({
      t: String(data.nightly.last_run),
      text: `夜跑 · ${data.nightly.status || ''}`,
      href: '/ops/jobs',
    })
  }
  if (latestBt) {
    timeline.push({
      t: formatDateTime(String(latestBt.created_at || '')),
      text: `回测 ${latestBt.status}${
        latestBt.metrics?.total_return != null
          ? ` · ${(Number(latestBt.metrics.total_return) * 100).toFixed(1)}%`
          : ''
      }`,
      href: `/research/backtests/${latestBt.id}`,
    })
  }
  for (const j of data?.recent_jobs || []) {
    if (j.status === 'queued' || j.status === 'running') {
      timeline.push({ t: formatDateTime(j.created_at), text: `${j.kind} · ${j.status}`, href: '/ops/jobs' })
    }
  }
  if (!timeline.length && data) timeline.push({ t: '—', text: '暂无近期活动' })

  const marketQuotes = useMemo((): QuoteItem[] => {
    const fromList = data?.market?.quotes
    if (fromList && fromList.length) return fromList
    return [data?.market?.index, data?.market?.gold, data?.market?.gold_sge].filter(
      (q): q is QuoteItem => Boolean(q),
    )
  }, [data])
  const news = data?.news || []
  const nightlyOk = data?.nightly?.status && !/disabled|error|fail/i.test(String(data.nightly.status))
  const strategyCount = data?.recent_strategies?.length ?? 0
  const backtestCount = data?.recent_backtests?.length ?? 0

  const chartData = useMemo(() => {
    const prefer = [
      'zstock_ohlcv',
      'zstock_capital_flow',
      'zstock_factor_market',
      'zstock_factor_sector',
      'zstock_factor_dragon',
      'zstock_factor_force',
    ]
    const map = new Map((data?.data_health || []).map((x) => [x.collection, x.count]))
    return prefer.map((name) => ({
      name: shortName(name),
      count: map.get(name) ?? 0,
    }))
  }, [data])

  const modules = [
    {
      title: '因子库',
      desc: '浏览因子、组合策略',
      href: '/research/factors',
      icon: <ExperimentOutlined />,
      status: 'ok' as const,
    },
    {
      title: '策略库',
      desc: `${strategyCount} 条近期策略`,
      href: '/research/strategies',
      icon: <ApartmentOutlined />,
      status: strategyCount > 0 ? ('ok' as const) : ('idle' as const),
    },
    {
      title: '数据源',
      desc: 'akshare / QMT 桥 / stockdb',
      href: '/ops/sources',
      icon: <CloudServerOutlined />,
      status: 'warn' as const,
    },
    {
      title: '数据管理',
      desc: 'Mongo 只读浏览',
      href: '/ops/data',
      icon: <DatabaseOutlined />,
      status: 'ok' as const,
    },
    {
      title: '任务与夜跑',
      desc: data?.nightly?.status ? `夜跑 ${data.nightly.status}` : 'Python 调度',
      href: '/ops/jobs',
      icon: <ScheduleOutlined />,
      status: nightlyOk ? ('ok' as const) : ('warn' as const),
    },
    {
      title: '交易订单',
      desc: `${data?.order_count ?? 0} 条订单`,
      href: '/trade/orders',
      icon: <ShoppingCartOutlined />,
      status: (data?.order_count ?? 0) > 0 ? ('ok' as const) : ('idle' as const),
    },
  ]

  const today = new Date().toLocaleDateString('zh-CN', {
    year: 'numeric',
    month: 'long',
    day: 'numeric',
    weekday: 'short',
  })

  return (
    <div className="page-stack">
      <div className="page-hero">
        <div>
          <Text type="secondary" className="page-kicker">
            Overview
          </Text>
          <Title level={2} style={{ margin: '4px 0 8px' }}>
            工作台
          </Title>
          <Paragraph type="secondary" style={{ marginBottom: 0 }}>
            {error || data?.headline || '加载今日状态…'}
          </Paragraph>
        </div>
        <Text type="secondary">{today}</Text>
      </div>

      {error && <Alert type="error" showIcon title={error} />}

      <Row gutter={[12, 12]}>
        <Col xs={24} sm={8}>
          <Card className="stat-card">
            <Statistic title="进行中任务" value={data?.running_jobs ?? '—'} />
          </Card>
        </Col>
        <Col xs={24} sm={8}>
          <Card className="stat-card">
            <Statistic title="订单数" value={data?.order_count ?? '—'} />
          </Card>
        </Col>
        <Col xs={24} sm={8}>
          <Card className="stat-card">
            <Statistic title="近期回测" value={backtestCount || '—'} />
          </Card>
        </Col>
      </Row>

      <Row gutter={[12, 12]}>
        <Col xs={24} lg={14}>
          <Card className="panel-card" title="数据体量">
            <div style={{ width: '100%', height: 260 }}>
              <ResponsiveContainer width="100%" height="100%">
                <BarChart data={chartData} margin={{ top: 8, right: 8, left: 0, bottom: 0 }}>
                  <CartesianGrid stroke="#e2e8f0" strokeDasharray="3 3" vertical={false} />
                  <XAxis dataKey="name" tick={{ fill: '#64748b', fontSize: 11 }} axisLine={false} tickLine={false} />
                  <YAxis
                    tick={{ fill: '#64748b', fontSize: 11 }}
                    axisLine={false}
                    tickLine={false}
                    width={56}
                    tickFormatter={(v) =>
                      v >= 1e6 ? `${(v / 1e6).toFixed(1)}M` : v >= 1e3 ? `${(v / 1e3).toFixed(0)}K` : String(v)
                    }
                  />
                  <Tooltip
                    contentStyle={{
                      borderRadius: 12,
                      border: '1px solid #e2e8f0',
                      boxShadow: '0 1px 3px rgba(0,0,0,0.05)',
                    }}
                    formatter={(value) => [Number(value).toLocaleString(), '文档数']}
                  />
                  <Bar dataKey="count" fill="#18181b" radius={[4, 4, 0, 0]} maxBarSize={36} />
                </BarChart>
              </ResponsiveContainer>
            </div>
          </Card>
        </Col>
        <Col xs={24} lg={10}>
          <Card className="panel-card" title="行情与状态">
            <Space orientation="vertical" size={12} style={{ width: '100%' }}>
              {marketQuotes.length ? (
                marketQuotes.map((q) => (
                  <Card key={q.code || q.name} size="small" className="quote-mini">
                    <Space orientation="vertical" size={2} style={{ width: '100%' }}>
                      <Text type="secondary">{q.name}</Text>
                      <Space>
                        <Text strong style={{ fontSize: 18, fontFamily: 'ui-monospace, Menlo, monospace' }}>
                          {fmtPrice(q.price, q.currency)}
                        </Text>
                        {q.change_pct != null && (
                          <Tag color={q.change_pct >= 0 ? 'error' : 'success'}>{fmtPct(q.change_pct)}</Tag>
                        )}
                      </Space>
                      <Text type="secondary" style={{ fontSize: 12 }}>
                        {q.cny_per_gram != null
                          ? `约 ${q.cny_per_gram.toFixed(2)} 元/克`
                          : q.asof || q.message || q.source || ''}
                      </Text>
                    </Space>
                  </Card>
                ))
              ) : (
                <Text type="secondary">行情加载中或暂不可用</Text>
              )}
              {[
                { k: '夜跑调度', v: data?.nightly?.status || '—' },
                { k: '下次运行', v: data?.nightly?.next_run || '—' },
                { k: '行情日期', v: data?.ohlcv_latest || '—' },
                { k: '行情刷新', v: data?.market?.fetched_at || '—' },
              ].map((item) => (
                <div className="kv-row" key={item.k}>
                  <Text type="secondary">{item.k}</Text>
                  <Text code>{item.v}</Text>
                </div>
              ))}
            </Space>
          </Card>
        </Col>
      </Row>

      <div>
        <Title level={4} style={{ marginBottom: 12 }}>
          模块
        </Title>
        <Row gutter={[12, 12]}>
          {modules.map((m) => (
            <Col xs={24} sm={12} lg={8} key={m.href}>
              <Card
                className="stat-card clickable"
                hoverable
                onClick={() => nav(m.href)}
              >
                <Space align="start" size={12}>
                  <span className="module-icon">{m.icon}</span>
                  <div>
                    <Space>
                      <Text strong>{m.title}</Text>
                      <Badge
                        status={m.status === 'ok' ? 'success' : m.status === 'warn' ? 'warning' : 'default'}
                      />
                    </Space>
                    <div>
                      <Text type="secondary">{m.desc}</Text>
                    </div>
                  </div>
                </Space>
              </Card>
            </Col>
          ))}
        </Row>
      </div>

      <Row gutter={[12, 12]}>
        <Col xs={24} lg={12}>
          <Card className="panel-card" title="活动时间线">
            {timeline.map((item, i) => (
              <div className="kv-row" key={`${item.t}-${i}`}>
                <div>
                  {item.href ? <Link to={item.href}>{item.text}</Link> : <Text>{item.text}</Text>}
                  <div>
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      {item.t || '—'}
                    </Text>
                  </div>
                </div>
              </div>
            ))}
          </Card>
        </Col>
        <Col xs={24} lg={12}>
          <Card className="panel-card" title="AI 资讯">
            {news.length ? (
              news.map((n, i) => (
                <div className="kv-row" key={`${n.title}-${i}`} style={{ alignItems: 'flex-start' }}>
                  <div>
                    <Text strong>{n.title}</Text>
                    {n.summary && (
                      <div>
                        <Text type="secondary">{n.summary}</Text>
                      </div>
                    )}
                    {n.url && (
                      <a href={n.url} target="_blank" rel="noreferrer">
                        原文 →
                      </a>
                    )}
                  </div>
                </div>
              ))
            ) : (
              <Text type="secondary">暂无 AI 汇总资讯</Text>
            )}
          </Card>
        </Col>
      </Row>
    </div>
  )
}
