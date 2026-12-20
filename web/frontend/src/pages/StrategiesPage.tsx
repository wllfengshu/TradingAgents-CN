import { useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { Alert, Button, Card, Popconfirm, Space, Table, Tag, Typography, message } from 'antd'
import { DeleteOutlined, PlusOutlined } from '@ant-design/icons'
import type { ColumnsType } from 'antd/es/table'
import { api, type StrategySummary } from '../api'
import { formatDateTime } from '../datetime'
import { LIBRARY_LAYER_LABEL } from '../components/FactorPicker'

const { Title, Paragraph, Text } = Typography

/** factor_summary 可能仍按 regime 拆分计数；按层取 max 避免动量+反转翻倍 */
function factorCount(s: StrategySummary): number {
  let n = 0
  for (const regimes of Object.values(s.factor_summary || {})) {
    const vals = Object.values(regimes).map((c) => Number(c) || 0)
    n += vals.length ? Math.max(...vals) : 0
  }
  return n
}

function layerBrief(s: StrategySummary): string {
  if (!s.factor_summary) return '—'
  return Object.entries(s.factor_summary)
    .map(([layer, regimes]) => {
      const vals = Object.values(regimes).map((c) => Number(c) || 0)
      const n = vals.length ? Math.max(...vals) : 0
      return `${LIBRARY_LAYER_LABEL[layer as keyof typeof LIBRARY_LAYER_LABEL] || layer} ${n}`
    })
    .join(' · ')
}

export default function StrategiesPage() {
  const nav = useNavigate()
  const [items, setItems] = useState<StrategySummary[]>([])
  const [error, setError] = useState('')
  const [busyId, setBusyId] = useState('')
  const [loading, setLoading] = useState(true)

  async function load() {
    setLoading(true)
    try {
      setItems((await api.listStrategies()).items)
      setError('')
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    void load()
  }, [])

  async function onDelete(s: StrategySummary) {
    setBusyId(s.id)
    setError('')
    try {
      await api.deleteStrategy(s.id)
      setItems((prev) => prev.filter((x) => x.id !== s.id))
      message.success(`已删除「${s.name}」`)
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setBusyId('')
    }
  }

  const columns: ColumnsType<StrategySummary> = [
    {
      title: '策略',
      dataIndex: 'name',
      render: (_, s) => (
        <div>
          <Text strong>{s.name}</Text>
          <div>
            <Text type="secondary" style={{ fontSize: 12 }}>
              {s.description || '无说明'}
            </Text>
          </div>
        </div>
      ),
    },
    {
      title: '因子',
      width: 100,
      render: (_, s) => {
        const n = factorCount(s)
        return <Tag color={n > 0 ? 'success' : 'default'}>{n} 个</Tag>
      },
    },
    {
      title: '分层',
      render: (_, s) => <Text type="secondary">{layerBrief(s)}</Text>,
    },
    {
      title: '更新',
      dataIndex: 'updated_at',
      width: 180,
      render: (v) => (
        <Text type="secondary" style={{ fontFamily: 'ui-monospace, SFMono-Regular, Menlo, monospace' }}>
          {v ? formatDateTime(v) : '—'}
        </Text>
      ),
    },
    {
      title: '',
      width: 88,
      render: (_, s) => (
        <div onClick={(e) => e.stopPropagation()}>
          <Popconfirm title={`确定删除策略「${s.name}」？`} onConfirm={() => void onDelete(s)}>
            <Button
              type="text"
              danger
              size="small"
              icon={<DeleteOutlined />}
              loading={busyId === s.id}
            >
              删除
            </Button>
          </Popconfirm>
        </div>
      ),
    },
  ]

  return (
    <div className="page-stack">
      <div className="page-hero">
        <div>
          <Text type="secondary" className="page-kicker">
            研究
          </Text>
          <Title level={2} style={{ margin: '4px 0 8px' }}>
            策略库
          </Title>
          <Paragraph type="secondary" style={{ marginBottom: 0 }}>
            已保存的因子组合。列表优先，点进详情再回测。
          </Paragraph>
        </div>
        <Button type="primary" icon={<PlusOutlined />} onClick={() => nav('/research/factors?compose=1')}>
          新建策略
        </Button>
      </div>

      {error && <Alert type="error" showIcon closable title={error} onClose={() => setError('')} />}

      <Card className="panel-card">
        <Table
          rowKey="id"
          loading={loading}
          columns={columns}
          dataSource={items}
          pagination={false}
          onRow={(s) => ({
            onClick: () => {
              if (!s.id) {
                setError('策略缺少 id，无法打开详情')
                return
              }
              nav(`/research/strategies/${s.id}`)
            },
            style: { cursor: 'pointer' },
          })}
          locale={{
            emptyText: (
              <Space orientation="vertical" align="center" style={{ padding: 24 }}>
                <Text type="secondary">暂无策略，请先在因子库组合选股因子。</Text>
                <Button type="link" onClick={() => nav('/research/factors?compose=1')}>
                  打开组合 →
                </Button>
              </Space>
            ),
          }}
        />
      </Card>
    </div>
  )
}
