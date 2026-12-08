import { useEffect, useState } from 'react'
import { Link, useParams } from 'react-router-dom'
import { Alert, Card, Col, Row, Space, Statistic, Tag, Typography } from 'antd'
import { api, type BacktestDetail } from '../api'
import EquityChart from '../components/EquityChart'

const { Title, Paragraph, Text } = Typography

function pct(v: unknown) {
  if (v == null) return '—'
  return `${(Number(v) * 100).toFixed(2)}%`
}

export default function BacktestPage() {
  const { id = '' } = useParams()
  const [doc, setDoc] = useState<BacktestDetail | null>(null)
  const [error, setError] = useState('')

  useEffect(() => {
    if (!id) return
    let alive = true
    const tick = async () => {
      try {
        const d = await api.getBacktest(id)
        if (!alive) return
        setDoc(d)
        setError('')
        if (d.status === 'running' || d.status === 'queued') {
          setTimeout(() => void tick(), 2000)
        }
      } catch (e) {
        if (!alive) return
        setError(e instanceof Error ? e.message : String(e))
        setTimeout(() => void tick(), 3000)
      }
    }
    void tick()
    return () => {
      alive = false
    }
  }, [id])

  const m = doc?.metrics || {}
  const statusColor =
    doc?.status === 'error' ? 'error' : doc?.status === 'ok' || doc?.status === 'done' ? 'success' : 'warning'

  return (
    <div className="page-stack">
      <div className="page-hero">
        <div>
          <Text type="secondary" className="page-kicker">
            研究 / 回测
          </Text>
          <Title level={2} style={{ margin: '4px 0 8px' }}>
            回测结果
          </Title>
          <Paragraph type="secondary" style={{ marginBottom: 0 }}>
            <Space wrap>
              <Tag color={statusColor}>{doc?.status || '加载中'}</Tag>
              <Link to={doc?.strategy_id ? `/research/strategies/${doc.strategy_id}` : '/research/strategies'}>
                回策略
              </Link>
              <Link to="/research/factors">因子库</Link>
            </Space>
          </Paragraph>
        </div>
      </div>

      {error && !doc && <Alert type="error" showIcon title={error} />}
      {error && doc && <Alert type="warning" showIcon title={`刷新失败（将自动重试）：${error}`} />}
      {doc?.error && <Alert type="error" showIcon title={doc.error} />}
      {(doc?.status === 'running' || doc?.status === 'queued') && !doc?.equity?.length && (
        <Alert type="info" showIcon title="回测进行中，页面会自动刷新…" />
      )}

      <Row gutter={[12, 12]}>
        <Col xs={12} md={8} lg={4}>
          <Card className="stat-card">
            <Statistic title="累计收益" value={pct(m.total_return)} />
          </Card>
        </Col>
        <Col xs={12} md={8} lg={5}>
          <Card className="stat-card">
            <Statistic title="年化" value={pct(m.annualized_return ?? m.annual_return)} />
          </Card>
        </Col>
        <Col xs={12} md={8} lg={5}>
          <Card className="stat-card">
            <Statistic title="最大回撤" value={pct(m.max_drawdown)} />
          </Card>
        </Col>
        <Col xs={12} md={8} lg={5}>
          <Card className="stat-card">
            <Statistic title="夏普" value={m.sharpe != null ? Number(m.sharpe).toFixed(2) : '—'} />
          </Card>
        </Col>
        <Col xs={12} md={8} lg={5}>
          <Card className="stat-card">
            <Statistic
              title="区间"
              value={doc?.start_date && doc?.end_date ? `${doc.start_date} ~ ${doc.end_date}` : '—'}
              styles={{ content: { fontSize: 14 } }}
            />
          </Card>
        </Col>
      </Row>

      <Card className="panel-card" title="权益曲线">
        <EquityChart data={doc?.equity || []} />
      </Card>
    </div>
  )
}
