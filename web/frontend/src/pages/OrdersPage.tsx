import { useEffect, useState } from 'react'
import { Alert, Button, Card, Form, Input, Space, Table, Tag, Typography } from 'antd'
import { ReloadOutlined, SearchOutlined } from '@ant-design/icons'
import type { ColumnsType } from 'antd/es/table'
import { api, type OrderRow } from '../api'

const { Title, Paragraph, Text } = Typography

export default function OrdersPage() {
  const [items, setItems] = useState<OrderRow[]>([])
  const [code, setCode] = useState('')
  const [status, setStatus] = useState('')
  const [env, setEnv] = useState('')
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(false)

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

  useEffect(() => {
    void load()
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
            只读查看委托与成交。
          </Paragraph>
        </div>
        <Button type="primary" icon={<ReloadOutlined />} onClick={() => void load()} loading={loading}>
          查询
        </Button>
      </div>

      {error && <Alert type="error" showIcon closable title={error} onClose={() => setError('')} />}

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
