import { useEffect, useMemo, useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import {
  Alert,
  Button,
  Card,
  Space,
  Table,
  Tag,
  Typography,
  message,
} from 'antd'
import { EditOutlined, PlayCircleOutlined } from '@ant-design/icons'
import type { ColumnsType } from 'antd/es/table'
import { api, type BacktestSummary, type FactorMeta, type StrategyDetail } from '../api'
import { formatDateTime } from '../datetime'
import {
  LAYERS,
  LAYER_LABEL,
  OPERATOR_LAYERS,
  OPERATOR_LAYER_LABEL,
  OPERATOR_LAYER_HINT,
  flattenLayerEntries,
  flattenOperatorEntries,
} from '../components/FactorPicker'
import RangeUniverseControls, {
  type UniverseMode,
  UNIVERSE_OPTIONS,
  validateRange,
} from '../components/RangeUniverseControls'

const { Title, Paragraph, Text } = Typography

export default function StrategyDetailPage() {
  const { id = '' } = useParams()
  const nav = useNavigate()
  const [doc, setDoc] = useState<StrategyDetail | null>(null)
  const [history, setHistory] = useState<BacktestSummary[]>([])
  const [catalog, setCatalog] = useState<FactorMeta[]>([])
  const [start, setStart] = useState('2024-01-01')
  const [end, setEnd] = useState('2024-12-31')
  const [universeMode, setUniverseMode] = useState<UniverseMode>('funnel')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    if (!id) return
    void (async () => {
      try {
        const [s, bts, c] = await Promise.all([
          api.getStrategy(id),
          api.listBacktests(id),
          api.factorCatalog(false),
        ])
        setDoc(s)
        setHistory(bts.items)
        setCatalog(c.items)
        const bt = (s.params?.backtest || {}) as Record<string, unknown>
        if (bt.start_date) setStart(String(bt.start_date))
        if (bt.end_date) setEnd(String(bt.end_date))
        const mode = (bt.universe_mode || s.params?.universe_mode) as string | undefined
        if (mode && UNIVERSE_OPTIONS.some((o) => o.value === mode)) {
          setUniverseMode(mode as UniverseMode)
        } else {
          setUniverseMode('funnel')
        }
      } catch (e) {
        setError(e instanceof Error ? e.message : String(e))
      }
    })()
  }, [id])

  const nameByField = useMemo(() => {
    const m = new Map<string, string>()
    for (const x of catalog) m.set(x.field, x.name_cn)
    return m
  }, [catalog])

  const af = doc?.params?.active_factors
  const modeLabel = UNIVERSE_OPTIONS.find((o) => o.value === universeMode)?.label || universeMode

  async function runBacktest() {
    if (!id) return
    const rangeErr = validateRange(start, end)
    if (rangeErr) {
      setError(rangeErr)
      return
    }
    setBusy(true)
    setError('')
    try {
      const res = await api.runBacktest(id, {
        start_date: start.trim(),
        end_date: end.trim(),
        use_precomputed: true,
        universe_mode: universeMode,
      })
      message.success(`已提交回测 · ${start}~${end} · ${modeLabel}`)
      nav(`/research/backtests/${res.backtest_id}`)
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setBusy(false)
    }
  }

  const historyCols: ColumnsType<BacktestSummary> = [
    {
      title: '状态',
      dataIndex: 'status',
      width: 100,
      render: (status: string) => {
        const color =
          status === 'error' ? 'error' : status === 'ok' || status === 'done' ? 'success' : 'warning'
        return <Tag color={color}>{status}</Tag>
      },
    },
    {
      title: '区间',
      render: (_, b) => (
        <Text code>
          {b.start_date} ~ {b.end_date}
        </Text>
      ),
    },
    {
      title: '收益',
      width: 110,
      render: (_, b) =>
        b.metrics?.total_return != null
          ? `${(Number(b.metrics.total_return) * 100).toFixed(2)}%`
          : '—',
    },
    {
      title: '时间',
      dataIndex: 'created_at',
      width: 180,
      render: (v) => <Text type="secondary">{v ? formatDateTime(v) : ''}</Text>,
    },
    {
      title: '操作',
      width: 100,
      render: (_, b) => <Link to={`/research/backtests/${b.id}`}>查看结果</Link>,
    },
  ]

  return (
    <div className="page-stack">
      <div className="page-hero">
        <div>
          <Text type="secondary" className="page-kicker">
            研究 / 策略
          </Text>
          <Title level={2} style={{ margin: '4px 0 8px' }}>
            {doc?.name || '策略'}
          </Title>
          <Paragraph type="secondary" style={{ marginBottom: 0 }}>
            {doc?.description || '无说明'}
          </Paragraph>
        </div>
        <Space wrap>
          <Button onClick={() => nav('/research/strategies')}>策略库</Button>
          <Button type="primary" icon={<EditOutlined />} onClick={() => nav(`/research/factors?id=${id}`)}>
            继续编辑
          </Button>
        </Space>
      </div>

      {error && <Alert type="error" showIcon closable title={error} onClose={() => setError('')} />}

      <Card className="panel-card" title="回测设置">
        <Paragraph type="secondary">
          选择区间与宇宙后发起回测；任务在后台执行，不会卡住页面。
        </Paragraph>
        <RangeUniverseControls
          start={start}
          end={end}
          universeMode={universeMode}
          onStart={setStart}
          onEnd={setEnd}
          onUniverseMode={setUniverseMode}
          startLabel="回测开始"
          endLabel="回测结束"
        />
        <Space style={{ marginTop: 16 }}>
          <Button
            type="primary"
            icon={<PlayCircleOutlined />}
            loading={busy}
            onClick={() => void runBacktest()}
          >
            发起回测
          </Button>
          <Text type="secondary">
            当前：{start} ~ {end} · {modeLabel}
          </Text>
        </Space>
      </Card>

      <Card className="panel-card" title="因子组合">
        {LAYERS.map((layer) => {
          const list = flattenLayerEntries(af, layer)
          if (!list.length) return null
          return (
            <div key={layer} style={{ marginBottom: 16 }}>
              <Text strong style={{ display: 'block', marginBottom: 8 }}>
                {LAYER_LABEL[layer]}
              </Text>
              <Space size={[6, 6]} wrap>
                {list.map((e) => (
                  <Tag key={e.field}>
                    {nameByField.get(e.field) || e.field} · w={e.weight} ·{' '}
                    {e.polarity === 'negative' ? '反向' : '正向'}
                  </Tag>
                ))}
              </Space>
            </div>
          )
        })}
        {OPERATOR_LAYERS.map((layer) => {
          const list = flattenOperatorEntries(af, layer)
          if (!list.length) return null
          return (
            <div key={layer} style={{ marginBottom: 16 }}>
              <Text strong style={{ display: 'block', marginBottom: 4 }}>
                {OPERATOR_LAYER_LABEL[layer]}
              </Text>
              <Paragraph type="secondary" style={{ margin: '0 0 8px', fontSize: 12 }}>
                {OPERATOR_LAYER_HINT[layer]} · 序列算子 / 门槛，无截面打分权重
              </Paragraph>
              <Space direction="vertical" size={6} style={{ width: '100%' }}>
                {list.map((e) => (
                  <div key={e.field}>
                    <Space size={8} wrap>
                      <Tag color={layer === 'etf' ? 'blue' : 'cyan'}>
                        {nameByField.get(e.field) || e.field}
                      </Tag>
                      <Text code style={{ fontSize: 12 }}>
                        {e.field}
                      </Text>
                      <Text type="secondary" style={{ fontSize: 12 }}>
                        {e.polarity === 'negative' ? '反向' : '正向'} · {e.role}
                      </Text>
                    </Space>
                  </div>
                ))}
              </Space>
            </div>
          )
        })}
        {!af && <Text type="secondary">无因子数据</Text>}
      </Card>

      <Card className="panel-card" title="历史回测">
        <Table rowKey="id" columns={historyCols} dataSource={history} pagination={false} />
      </Card>
    </div>
  )
}
