import { useCallback, useEffect, useMemo, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import {
  Alert,
  Badge,
  Button,
  Card,
  Col,
  Row,
  Space,
  Statistic,
  Table,
  Tag,
  Typography,
} from 'antd'
import {
  ApartmentOutlined,
  CloudServerOutlined,
  DatabaseOutlined,
  ExperimentOutlined,
  ReloadOutlined,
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

function levelColor(level?: string) {
  if (level === 'bad') return 'error'
  if (level === 'warn') return 'warning'
  if (level === 'ok') return 'success'
  return 'default'
}

function levelText(level?: string) {
  if (level === 'bad') return '异常'
  if (level === 'warn') return '注意'
  if (level === 'ok') return '正常'
  return '未知'
}

export default function WorkbenchPage() {
  const nav = useNavigate()
  const [data, setData] = useState<WorkbenchSummary | null>(null)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(false)

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const summary = await api.workbenchSummary()
      setData(summary)
      setError('')
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void load()
    const timer = window.setInterval(() => {
      void load()
    }, 60000)
    return () => window.clearInterval(timer)
  }, [load])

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
  const trustLevel = data?.trust?.level
  const actions = data?.actions || []

  const chartData = useMemo(() => {
    const prefer = [
      'ohlcv',
      'capital_flow',
      'factor_market',
      'factor_sector',
      'factor_dragon',
      'factor_force',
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
      desc: 'PostgreSQL 只读浏览',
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

  const session = data?.session
  const shadow = data?.shadow
  const execution = data?.execution
  const runtime = data?.runtime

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
        <Space>
          <Text type="secondary">{today}</Text>
          <Button size="small" icon={<ReloadOutlined />} loading={loading} onClick={() => void load()}>
            刷新
          </Button>
        </Space>
      </div>

      {error && <Alert type="error" showIcon title={error} />}

      {data?.trust && (
        <Alert
          type={trustLevel === 'bad' ? 'error' : trustLevel === 'warn' ? 'warning' : 'success'}
          showIcon
          title={`${levelText(trustLevel)} · ${data.trust.summary}`}
        />
      )}

      <div className="trust-row">
          <Card className="stat-card" title="交易日与日历">
            <Space orientation="vertical" size={6}>
              <Tag color={session?.trading == null ? 'error' : session.trading ? 'processing' : 'default'}>
                {session?.label || '—'}
              </Tag>
              <Text>今天 {session?.today || '—'}</Text>
              <Text type="secondary">下一交易日 {session?.next_trading_day || '—'}</Text>
              <Text type="secondary">
                日历覆盖到 {session?.calendar_through ?? '—'} 年
                {session?.next_year_ready ? '' : ' · 下一年未同步'}
              </Text>
            </Space>
          </Card>
          <Card
            className="stat-card clickable"
            title="影子账"
            onClick={() =>
              nav(
                session?.expected_shadow_date
                  ? `/trade/shadow?trade_date=${session.expected_shadow_date}`
                  : '/trade/shadow',
              )
            }
          >
            <Space orientation="vertical" size={6}>
              {shadow?.read_error ? (
                <Tag color="error">读库失败</Tag>
              ) : shadow?.exists ? (
                <Tag color="success">已有快照</Tag>
              ) : (
                <Tag color="error">缺少快照</Tag>
              )}
              <Text>应有 {shadow?.expected_trade_date || session?.expected_shadow_date || '—'}</Text>
              <Text type="secondary">信号日 {shadow?.signal_trade_date || '—'}</Text>
              <Text type="secondary">
                {shadow?.market_grade || '—'} · {shadow?.book_state || '—'} · {shadow?.holding_count ?? 0} 只
              </Text>
              {shadow?.read_error && <Text type="danger">{shadow.read_error}</Text>}
            </Space>
          </Card>
          <Card className="stat-card clickable" title="执行结果" onClick={() => nav('/trade/orders')}>
            <Space orientation="vertical" size={6}>
              <Tag color={levelColor(execution?.level)}>
                {execution?.failed_count ? `${execution.failed_count} 笔未完成` : levelText(execution?.level)}
              </Tag>
              <Text>交易日 {execution?.trade_date || '—'}</Text>
              <Text type="secondary">
                订单 {execution?.order_count ?? 0} · 未完结 {execution?.open_count ?? 0}
              </Text>
              {execution?.note && <Text type="secondary">{execution.note}</Text>}
              {(execution?.failures || []).slice(0, 2).map((item) => (
                <Text key={String(item.order_id || item.code)} type="danger">
                  {item.code || item.order_id} {item.status} {item.reason || ''}
                </Text>
              ))}
            </Space>
          </Card>
          <Card className="stat-card" title="运行环境">
            <Space orientation="vertical" size={6}>
              <Text>
                数据库{' '}
                <Tag color={runtime?.database?.ok ? 'success' : 'error'}>
                  {runtime?.database?.ok ? '可用' : '不可用'}
                </Tag>
              </Text>
              <Text>
                QMT 桥{' '}
                <Tag color={levelColor(runtime?.bridge?.level)}>{runtime?.bridge?.status || '—'}</Tag>
              </Text>
              {(runtime?.disks || []).map((disk) => (
                <Text key={disk.label} type="secondary">
                  {disk.label} 剩余 {disk.free_gb ?? '—'} GB
                </Text>
              ))}
              <Text type="secondary">{runtime?.backup?.detail || '备份状态未知'}</Text>
              <Text>
                实盘{' '}
                <Tag color={runtime?.live_switch?.paused ? 'error' : 'success'}>
                  {runtime?.live_switch?.paused ? '已暂停' : '允许下单'}
                </Tag>
              </Text>
              <Button
                size="small"
                danger={!runtime?.live_switch?.paused}
                onClick={() => {
                  const paused = !runtime?.live_switch?.paused
                  const ok = window.confirm(
                    paused
                      ? '暂停后将拒绝新的实盘委托，夜跑、影子账和复盘继续。确认暂停？'
                      : '恢复后将重新允许实盘下单。确认恢复？',
                  )
                  if (!ok) return
                  void api.setLiveSwitch(paused, paused ? '工作台手动暂停' : '工作台手动恢复').then(() => load())
                }}
              >
                {runtime?.live_switch?.paused ? '恢复实盘' : '暂停实盘'}
              </Button>
            </Space>
          </Card>
          <Card className="stat-card" title="需要处理">
            {actions.length ? (
              <Space orientation="vertical" size={8} style={{ width: '100%' }}>
                {actions.map((item) => (
                  <div key={`${item.level}-${item.title}`}>
                    <Space size={6} wrap>
                      <Tag color={levelColor(item.level)}>{levelText(item.level)}</Tag>
                      <Link to={item.href || '/'}>{item.title}</Link>
                    </Space>
                    <div>
                      <Text type="secondary" style={{ fontSize: 12 }}>
                        {item.detail}
                      </Text>
                    </div>
                  </div>
                ))}
              </Space>
            ) : (
              <Text type="secondary">{data ? '今天没有需要处理的事' : '加载中…'}</Text>
            )}
          </Card>
      </div>

      <Card className="panel-card" title="数据新鲜度">
        <Table
          size="small"
          pagination={false}
          rowKey="collection"
          dataSource={data?.freshness || []}
          columns={[
            { title: '表', dataIndex: 'collection', render: (v: string) => shortName(v) },
            {
              title: '行数',
              dataIndex: 'count',
              render: (v: number | undefined) => (v == null ? '—' : v.toLocaleString('zh-CN')),
            },
            { title: '最新交易日', dataIndex: 'latest_trade_date', render: (v: string | null) => v || '—' },
            { title: '应有交易日', dataIndex: 'expected_trade_date', render: (v: string | null) => v || '—' },
            {
              title: '状态',
              dataIndex: 'lagging',
              render: (lagging: boolean) => (
                <Tag color={lagging ? 'warning' : 'success'}>{lagging ? '落后' : '正常'}</Tag>
              ),
            },
          ]}
        />
      </Card>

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

      <Card className="panel-card" title="行情与状态">
        {marketQuotes.length ? (
          <div className="quote-row">
            {marketQuotes.map((q) => (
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
            ))}
          </div>
        ) : (
          <Text type="secondary">行情加载中或暂不可用</Text>
        )}
        <div className="status-row">
          {[
            { k: '夜跑调度', v: data?.nightly?.status || '—' },
            { k: '下次运行', v: data?.nightly?.next_run || '—' },
            { k: '行情日期', v: data?.ohlcv_latest || '—' },
            { k: '行情刷新', v: data?.market?.fetched_at || '—' },
          ].map((item) => (
            <div className="status-item" key={item.k}>
              <Text type="secondary">{item.k}</Text>
              <Text code>{item.v}</Text>
            </div>
          ))}
        </div>
      </Card>

      <Row gutter={[12, 12]}>
        <Col xs={24}>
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

      <Card className="panel-card" title="AI 资讯">
        {news.length ? (
          <div className="news-row">
            {news.map((n, i) => (
              <div className="news-item" key={`${n.title}-${i}`}>
                <Text strong>{n.title}</Text>
                {n.published_at && (
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    {n.published_at}
                  </Text>
                )}
                {n.summary && <Text type="secondary">{n.summary}</Text>}
                {n.url && (
                  <a href={n.url} target="_blank" rel="noreferrer">
                    原文 →
                  </a>
                )}
              </div>
            ))}
          </div>
        ) : (
          <Text type="secondary">暂无 AI 汇总资讯</Text>
        )}
      </Card>
    </div>
  )
}
