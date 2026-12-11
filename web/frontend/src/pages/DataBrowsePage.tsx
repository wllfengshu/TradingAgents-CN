import { useCallback, useEffect, useMemo, useState } from 'react'
import {
  Alert,
  Badge,
  Button,
  Card,
  Col,
  DatePicker,
  Empty,
  Flex,
  Input,
  Row,
  Space,
  Spin,
  Table,
  Tag,
  Typography,
  message,
} from 'antd'
import { CopyOutlined, DatabaseOutlined, ReloadOutlined, SearchOutlined } from '@ant-design/icons'
import type { ColumnsType } from 'antd/es/table'
import dayjs from 'dayjs'
import { api, type MongoCollection, type MongoStatus } from '../api'
import { loadMongoBrowseCache, saveMongoBrowseCache } from '../mongoBrowseCache'

const { Title, Paragraph, Text } = Typography

// 和后端 /api/mongo/query 的默认 page_size 保持一致（见
// web/backend/routers/mongo_browser.py::query_collection）。
const PAGE_SIZE = 10

function formatCell(v: unknown): string {
  if (v == null) return ''
  if (typeof v === 'object') return JSON.stringify(v)
  return String(v)
}

export default function DataBrowsePage() {
  const cached = loadMongoBrowseCache()
  const [status, setStatus] = useState<MongoStatus | null>(cached.status)
  const [collections, setCollections] = useState<MongoCollection[]>(cached.collections)
  const [selected, setSelected] = useState(cached.selected)
  const [code, setCode] = useState(cached.code)
  const [start, setStart] = useState(cached.start)
  const [end, setEnd] = useState(cached.end)
  const [advanced, setAdvanced] = useState(cached.advanced)
  const [filterJson, setFilterJson] = useState(cached.filterJson)
  const [page, setPage] = useState(cached.page)
  const [rows, setRows] = useState<Record<string, unknown>[]>(cached.rows)
  const [fields, setFields] = useState<string[]>(cached.fields)
  const [total, setTotal] = useState(cached.total)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [metaBusy, setMetaBusy] = useState(false)
  const [selectedMeta, setSelectedMeta] = useState<MongoCollection | null>(null)

  const persist = useCallback((patch: Parameters<typeof saveMongoBrowseCache>[0]) => {
    saveMongoBrowseCache(patch)
  }, [])

  const loadStatus = useCallback(async () => {
    try {
      const s = await api.mongoStatus()
      setStatus(s)
      persist({ status: s })
      return s
    } catch (e) {
      const s: MongoStatus = {
        ok: false,
        host: '—',
        port: 0,
        database: '—',
        message: e instanceof Error ? e.message : String(e),
      }
      setStatus(s)
      persist({ status: s })
      return s
    }
  }, [persist])

  const loadCollections = useCallback(async () => {
    try {
      setError('')
      const cols = await api.mongoCollections()
      setCollections(cols.items)
      setSelected((prev) => {
        const next = prev || cols.items[0]?.name || ''
        persist({ collections: cols.items, selected: next })
        return next
      })
      return cols.items
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
      return null
    }
  }, [persist])

  useEffect(() => {
    let alive = true
    void (async () => {
      setMetaBusy(true)
      try {
        // 集合目录只列名，始终刷新；本地缓存仅作首屏占位
        await Promise.all([loadStatus(), loadCollections()])
      } finally {
        if (alive) setMetaBusy(false)
      }
    })()
    return () => {
      alive = false
    }
  }, [loadStatus, loadCollections])

  useEffect(() => {
    if (!selected) {
      setSelectedMeta(null)
      return
    }
    let alive = true
    setSelectedMeta(null)
    void (async () => {
      try {
        const meta = await api.mongoCollectionMeta(selected)
        if (alive) setSelectedMeta(meta)
      } catch {
        if (alive) setSelectedMeta({ name: selected })
      }
    })()
    return () => {
      alive = false
    }
  }, [selected])

  async function testMongo() {
    setMetaBusy(true)
    try {
      await loadStatus()
    } finally {
      setMetaBusy(false)
    }
  }

  async function loadMeta() {
    setMetaBusy(true)
    try {
      await Promise.all([loadStatus(), loadCollections()])
    } finally {
      setMetaBusy(false)
    }
  }

  async function query(nextPage = page, col = selected) {
    if (!col) return
    setBusy(true)
    setError('')
    try {
      const res = await api.mongoQuery({
        collection: col,
        code: code || undefined,
        start: start || undefined,
        end: end || undefined,
        filter: filterJson.trim() || undefined,
        page: nextPage,
        page_size: PAGE_SIZE,
      })
      setRows(res.items)
      setFields(res.fields)
      setTotal(res.total_estimate)
      setPage(res.page)
      persist({
        selected: col,
        code,
        start,
        end,
        filterJson,
        page: res.page,
        rows: res.items,
        fields: res.fields,
        total: res.total_estimate,
      })
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy(false)
    }
  }

  useEffect(() => {
    if (!selected) return
    const c = loadMongoBrowseCache()
    if (c.selected === selected && c.rows.length > 0) {
      setRows(c.rows)
      setFields(c.fields)
      setTotal(c.total)
      setPage(c.page || 1)
      return
    }
    void query(1, selected)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selected])

  const displayFields = fields.filter((f) => f !== '_id').slice(0, 8)

  const columns: ColumnsType<Record<string, unknown>> = useMemo(() => {
    const cols: ColumnsType<Record<string, unknown>> = displayFields.map((f) => ({
      title: f,
      dataIndex: f,
      ellipsis: true,
      render: (v) => <Text code style={{ fontSize: 12 }}>{formatCell(v)}</Text>,
    }))
    cols.push({
      title: '',
      width: 88,
      render: (_, row) => (
        <Button
          type="link"
          size="small"
          icon={<CopyOutlined />}
          onClick={async () => {
            await navigator.clipboard.writeText(JSON.stringify(row, null, 2))
            message.success('已复制 JSON')
          }}
        >
          JSON
        </Button>
      ),
    })
    return cols
  }, [displayFields])

  return (
    <div className="page-stack">
      <div className="page-hero">
        <div>
          <Text type="secondary" className="page-kicker">
            运维
          </Text>
          <Title level={2} style={{ margin: '4px 0 8px' }}>
            数据管理
          </Title>
          <Paragraph type="secondary" style={{ marginBottom: 0 }}>
            只读浏览 Mongo 集合与文档。
          </Paragraph>
        </div>
        <Space wrap>
          <Button icon={<DatabaseOutlined />} loading={metaBusy} onClick={() => void testMongo()}>
            测试 Mongo
          </Button>
          <Button icon={<ReloadOutlined />} loading={metaBusy} onClick={() => void loadMeta()}>
            刷新集合
          </Button>
        </Space>
      </div>

      {error && <Alert type="error" showIcon closable title={error} onClose={() => setError('')} />}

      <Card className="panel-card" size="small">
        <Flex justify="space-between" align="center" wrap gap={12}>
          <Space>
            <Badge status={status == null ? 'default' : status.ok ? 'success' : 'error'} />
            <div>
              <Text type="secondary" style={{ fontSize: 12, display: 'block' }}>
                Mongo 连接
              </Text>
              <Space wrap size={8}>
                <Tag color={status == null ? 'default' : status.ok ? 'success' : 'error'}>
                  {status == null ? '检测中…' : status.ok ? '正常' : '异常'}
                </Tag>
                <Text code>
                  {status ? `${status.host}:${status.port}/${status.database}` : '—'}
                </Text>
                {status?.message && <Text type="secondary">{status.message}</Text>}
              </Space>
            </div>
          </Space>
          <Text type="secondary">{collections.length} 个集合</Text>
        </Flex>
      </Card>

      <Row gutter={[12, 12]}>
        <Col xs={24} lg={7}>
          <Card className="panel-card" title="集合目录" styles={{ body: { padding: 0 } }}>
            <div style={{ maxHeight: 620, overflow: 'auto' }}>
              {metaBusy && !collections.length ? (
                <div style={{ padding: 24, textAlign: 'center' }}>
                  <Spin />
                </div>
              ) : collections.length ? (
                collections.map((c) => (
                  <button
                    key={c.name}
                    type="button"
                    className={`collection-item${selected === c.name ? ' active' : ''}`}
                    onClick={() => {
                      if (c.name === selected) return
                      setSelected(c.name)
                      setPage(1)
                      setRows([])
                      setFields([])
                      setTotal(0)
                      persist({ selected: c.name, page: 1, rows: [], fields: [], total: 0 })
                    }}
                  >
                    <Text strong style={{ fontSize: 13, display: 'block' }}>
                      {c.name}
                    </Text>
                  </button>
                ))
              ) : (
                <div style={{ padding: 24 }}>
                  <Empty
                    image={Empty.PRESENTED_IMAGE_SIMPLE}
                    description={metaBusy ? '加载中…' : '暂无集合，点「刷新集合」'}
                  />
                </div>
              )}
            </div>
          </Card>
        </Col>

        <Col xs={24} lg={17}>
          <Card
            className="panel-card"
            title={
              <Space wrap>
                <span>文档查询</span>
                <Text type="secondary">· {selected || '未选择'}</Text>
                {selectedMeta?.count != null && (
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    约 {selectedMeta.count.toLocaleString()} 条
                    {selectedMeta.latest_trade_date ? ` · 最新 ${selectedMeta.latest_trade_date}` : ''}
                  </Text>
                )}
              </Space>
            }
          >
            <Space wrap style={{ marginBottom: 12 }}>
              <Input
                allowClear
                prefix={<SearchOutlined />}
                placeholder="代码"
                value={code}
                onChange={(e) => {
                  setCode(e.target.value)
                  persist({ code: e.target.value })
                }}
                style={{ width: 120 }}
              />
              <DatePicker
                placeholder="开始"
                value={start ? dayjs(start) : null}
                onChange={(d) => {
                  const v = d ? d.format('YYYY-MM-DD') : ''
                  setStart(v)
                  persist({ start: v })
                }}
              />
              <DatePicker
                placeholder="结束"
                value={end ? dayjs(end) : null}
                onChange={(d) => {
                  const v = d ? d.format('YYYY-MM-DD') : ''
                  setEnd(v)
                  persist({ end: v })
                }}
              />
              <Button type="primary" loading={busy} disabled={!selected} onClick={() => void query(1)}>
                查询
              </Button>
              <Button type="link" onClick={() => {
                setAdvanced((v) => {
                  persist({ advanced: !v })
                  return !v
                })
              }}>
                {advanced ? '收起高级条件' : '高级 JSON filter'}
              </Button>
            </Space>

            {advanced && (
              <Input.TextArea
                rows={3}
                placeholder='例如 {"period":"day"}'
                value={filterJson}
                onChange={(e) => {
                  setFilterJson(e.target.value)
                  persist({ filterJson: e.target.value })
                }}
                style={{ marginBottom: 12 }}
              />
            )}

            <Text type="secondary" style={{ display: 'block', marginBottom: 8, fontSize: 12 }}>
              本页 {rows.length} · 估计 {total.toLocaleString()} · 第 {page} 页
            </Text>

            <Table
              size="small"
              rowKey={(row) => String(row._id ?? JSON.stringify(row).slice(0, 80))}
              loading={busy}
              columns={columns}
              dataSource={rows}
              scroll={{ x: true }}
              pagination={false}
              locale={{
                emptyText: (
                  <Empty
                    image={Empty.PRESENTED_IMAGE_SIMPLE}
                    description={selected ? '无匹配结果 / 暂无文档' : '请选择集合'}
                  />
                ),
              }}
            />

            <Space style={{ marginTop: 12 }}>
              <Button disabled={busy || page <= 1} onClick={() => void query(page - 1)}>
                上一页
              </Button>
              <Button disabled={busy || page * PAGE_SIZE >= total} onClick={() => void query(page + 1)}>
                下一页
              </Button>
            </Space>
          </Card>
        </Col>
      </Row>
    </div>
  )
}
