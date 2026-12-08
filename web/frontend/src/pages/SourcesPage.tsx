import { useCallback, useEffect, useState } from 'react'
import {
  Alert,
  Button,
  Card,
  Col,
  Empty,
  Row,
  Space,
  Statistic,
  Tag,
  Typography,
} from 'antd'
import { ApiOutlined, ReloadOutlined, ThunderboltOutlined } from '@ant-design/icons'
import { api, type SourceStatus } from '../api'

const { Title, Paragraph, Text } = Typography

function tagColor(status: string) {
  if (status === '正常') return 'success'
  if (status === '异常') return 'error'
  if (status === '未配置') return 'warning'
  return 'default'
}

function displayStatus(it: SourceStatus) {
  return it.status || '未知'
}

export default function SourcesPage() {
  const [items, setItems] = useState<SourceStatus[]>([])
  const [error, setError] = useState('')
  const [busy, setBusy] = useState('')

  const refresh = useCallback(async () => {
    try {
      setError('')
      setItems((await api.sourcesStatus()).items)
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    }
  }, [])

  useEffect(() => {
    void refresh()
  }, [refresh])

  async function test(source: 'akshare' | 'qmt_bridge' | 'stockdb' | 'all') {
    setBusy(source)
    setError('')
    try {
      const res = await api.sourcesTest(source)
      const map = new Map(res.items.map((x) => [x.id, x]))
      setItems((prev) => {
        if (source === 'all') return res.items
        return prev.map((p) => map.get(p.id) || p)
      })
      if (source !== 'all' && !items.length) setItems(res.items)
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy('')
      await refresh()
    }
  }

  const okCount = items.filter((x) => x.status === '正常').length
  const attention = items.length ? items.length - okCount : 0

  return (
    <div className="page-stack">
      <div className="page-hero">
        <div>
          <Text type="secondary" className="page-kicker">
            运维
          </Text>
          <Title level={2} style={{ margin: '4px 0 8px' }}>
            数据源
          </Title>
          <Paragraph type="secondary" style={{ marginBottom: 0 }}>
            查看并测试 akshare / QMT 桥 / stockdb，不写库、不改配置。
          </Paragraph>
        </div>
        <Space wrap>
          <Button
            type="primary"
            icon={<ThunderboltOutlined />}
            loading={busy === 'all'}
            disabled={!!busy && busy !== 'all'}
            onClick={() => void test('all')}
          >
            全部探测
          </Button>
          <Button icon={<ReloadOutlined />} disabled={!!busy} onClick={() => void refresh()}>
            刷新状态
          </Button>
        </Space>
      </div>

      {error && <Alert type="error" showIcon closable title={error} onClose={() => setError('')} />}

      <Row gutter={[12, 12]}>
        <Col xs={24} sm={8}>
          <Card className="stat-card">
            <Statistic title="数据源" value={items.length || '—'} prefix={<ApiOutlined />} />
          </Card>
        </Col>
        <Col xs={24} sm={8}>
          <Card className="stat-card">
            <Statistic title="正常" value={items.length ? okCount : '—'} styles={{ content: { color: '#059669' } }} />
          </Card>
        </Col>
        <Col xs={24} sm={8}>
          <Card className="stat-card">
            <Statistic title="异常 / 未配" value={items.length ? attention : '—'} />
          </Card>
        </Col>
      </Row>

      <Row gutter={[12, 12]}>
        {items.map((it) => {
          const status = displayStatus(it)
          return (
            <Col xs={24} md={12} lg={8} key={it.id}>
              <Card
                className="panel-card"
                title={
                  <Space orientation="vertical" size={0}>
                    <Text strong>{it.name}</Text>
                    <Text type="secondary" code style={{ fontSize: 12 }}>
                      {it.id}
                    </Text>
                  </Space>
                }
                extra={<Tag color={tagColor(status)}>{status}</Tag>}
                actions={[
                  <Button
                    key="test"
                    type="link"
                    loading={busy === it.id}
                    disabled={!!busy && busy !== it.id}
                    onClick={() => void test(it.id as 'akshare' | 'qmt_bridge' | 'stockdb')}
                  >
                    测试连接
                  </Button>,
                ]}
              >
                <Space orientation="vertical" size={8} style={{ width: '100%' }}>
                  <div>
                    <Text type="secondary">端点 </Text>
                    <Text code>{it.endpoint || '—'}</Text>
                  </div>
                  <div>
                    <Text type="secondary">延迟 </Text>
                    <Text>{it.latency_ms != null ? `${it.latency_ms} ms` : '—'}</Text>
                  </div>
                  <div>
                    <Text type="secondary">最近探测 </Text>
                    <Text>{it.checked_at || '尚未探测'}</Text>
                  </div>
                  {it.message && <Text type="secondary">{it.message}</Text>}
                </Space>
              </Card>
            </Col>
          )
        })}
      </Row>

      {!items.length && (
        <Card className="panel-card">
          <Empty description="暂无状态数据，点击上方「全部探测」开始检查连接。">
            <Button type="primary" loading={busy === 'all'} onClick={() => void test('all')}>
              全部探测
            </Button>
          </Empty>
        </Card>
      )}
    </div>
  )
}
