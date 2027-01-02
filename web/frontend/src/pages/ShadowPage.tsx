import { useCallback, useEffect, useMemo, useState } from 'react'
import {
  Alert,
  Button,
  Card,
  Col,
  Empty,
  Progress,
  Row,
  Select,
  Space,
  Spin,
  Statistic,
  Table,
  Tag,
  Tooltip,
  Typography,
} from 'antd'
import { QuestionCircleOutlined, ReloadOutlined } from '@ant-design/icons'
import type { ColumnsType } from 'antd/es/table'
import { useSearchParams } from 'react-router-dom'
import { api, type ShadowHolding, type ShadowSnapshot, type ShadowSnapshotResult } from '../api'
import PerformanceCard from './PerformanceCard'

const { Title, Paragraph, Text } = Typography

function gradeColor(grade: string | null): string {
  if (grade === 'red') return 'error'
  if (grade === 'yellow') return 'warning'
  if (grade === 'green') return 'success'
  return 'default'
}

function volatilityColor(regime: string): string {
  // 高波=红（风险高，需缩仓）、正常（常态）=黄、低波=绿
  if (regime === 'high') return 'error'
  if (regime === 'low') return 'success'
  return 'warning'
}

/** 卡片标题 + 右上角字段说明（hover 问号显示）。 */
function FieldTitle({ title, hint }: { title: string; hint: string }) {
  return (
    <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
      <Text type="secondary">{title}</Text>
      <Tooltip title={hint}>
        <QuestionCircleOutlined style={{ color: '#94a3b8', cursor: 'help' }} />
      </Tooltip>
    </div>
  )
}

const GRADE_HINT =
  '由沪深300收盘价相对 120 日均线的偏离度判定：红灯=防守、黄灯=中性、绿灯=进攻。偏离越过阈值后需连续 5 个交易日确认才切换，避免频繁抖动。'
const VOLATILITY_HINT =
  '沪深300近 20 日年化波动率在 252 日历史中的分位：划分为低波、常态、高波三档；高波档缩减股票+行业 ETF 风险仓，差额转入低波防御；分位越高、风险仓系数越低。'
const REBALANCE_BADGE: Record<string, { color: string; text: string }> = {
  completed: { color: 'success', text: '完成调仓' },
  partial: { color: 'warning', text: '部分完成' },
  failed: { color: 'error', text: '调仓失败' },
  unfilled: { color: 'warning', text: '未成交' },
  pending: { color: 'processing', text: '待执行' },
  unchanged: { color: 'default', text: '无需调仓' },
}

function rebalanceTag(h: ShadowHolding) {
  const badge = REBALANCE_BADGE[h.rebalance_status] ?? REBALANCE_BADGE.pending
  const detail = h.rebalance_detail
  const tip = detail
    ? `早盘报单：${detail.early}；盘后终态：${detail.postmarket ?? '未生成'}。成交/拒单明细请在「订单」页查看。`
    : '成交/拒单明细请在「订单」页查看。'
  return (
    <Tooltip title={tip}>
      <Tag color={badge.color}>{h.rebalance_result_label || badge.text}</Tag>
    </Tooltip>
  )
}

export default function ShadowPage() {
  const [params] = useSearchParams()
  // 订单页「影子账对照」跳过来时带上 trade_date / code，直接选中当天快照并标出来源行。
  const urlDate = params.get('trade_date')
  const urlCode = params.get('code')
  const [data, setData] = useState<ShadowSnapshotResult | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [selectedDate, setSelectedDate] = useState<string | null>(urlDate)

  const load = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const res = await api.shadowSnapshots()
      setData(res)
      setSelectedDate((prev) =>
        prev && res.history.some((s) => s.trade_date === prev)
          ? prev
          : (urlDate && res.history.some((s) => s.trade_date === urlDate)
              ? urlDate
              : (res.latest?.trade_date ?? null)),
      )
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setLoading(false)
    }
  }, [urlDate])

  useEffect(() => {
    void load()
  }, [load])

  const snapshots = data?.history ?? []
  const selected: ShadowSnapshot | null = useMemo(
    () => snapshots.find((s) => s.trade_date === selectedDate) ?? data?.latest ?? null,
    [snapshots, selectedDate, data?.latest],
  )

  const columns: ColumnsType<ShadowHolding> = [
    {
      title: '代码',
      dataIndex: 'code',
      key: 'code',
      width: 140,
      render: (v: string) => (
        <Space size={4}>
          <Text code strong={v === urlCode}>{v}</Text>
          {v === urlCode && <Tag color="blue">订单来源</Tag>}
        </Space>
      ),
    },
    { title: '名称', dataIndex: 'name', key: 'name' },
    {
      title: '目标权重',
      dataIndex: 'weight',
      key: 'weight',
      width: 220,
      sorter: (a, b) => a.weight - b.weight,
      defaultSortOrder: 'descend',
      render: (w: number) => (
        <Space style={{ width: '100%' }}>
          <Progress
            percent={Math.round(w * 1000) / 10}
            size="small"
            style={{ width: 120, marginBottom: 0 }}
            showInfo={false}
          />
          <Text strong>{(w * 100).toFixed(2)}%</Text>
        </Space>
      ),
    },
    {
      title: '是否完成调仓',
      dataIndex: 'rebalance_status',
      key: 'rebalance_status',
      width: 140,
      render: (_: unknown, h: ShadowHolding) => rebalanceTag(h),
    },
  ]

  return (
    <div>
      <div className="page-title">
        <Title level={3}>影子账</Title>
        <Paragraph type="secondary">
          每个交易日 20:00 夜跑生成影子帐：流水线日志记在 logs/nightly_pipeline/执行当晚日期.log；影子账记录在数据库中（跨周末会跳日）。
        </Paragraph>
      </div>

      <Space style={{ marginBottom: 16 }}>
        <Text type="secondary">快照日期：</Text>
        <Select
          value={selectedDate ?? undefined}
          onChange={setSelectedDate}
          style={{ width: 180 }}
          loading={loading}
          options={snapshots.map((s) => ({ value: s.trade_date, label: s.trade_date }))}
          placeholder="选择交易日"
        />
        <Button
          type="link"
          onClick={() => void load()}
          loading={loading}
          icon={loading ? undefined : <ReloadOutlined />}
          size="small"
        >
          刷新
        </Button>
      </Space>

      {error && (
        <Alert type="error" showIcon message="加载影子账户失败" description={error} style={{ marginBottom: 16 }} />
      )}
      {data && !data.available && !error && (
        <Alert type="warning" showIcon message="暂无影子账户数据" description={data.error ?? '夜跑尚未生成影子账快照'} style={{ marginBottom: 16 }} />
      )}
      {data?.error && data.available && (
        <Alert type="warning" showIcon message="部分快照读取异常" description={data.error} style={{ marginBottom: 16 }} />
      )}

      {loading && !data ? (
        <div style={{ textAlign: 'center', padding: 60 }}><Spin size="large" /></div>
      ) : selected ? (
        <>
          <Row gutter={[12, 12]} style={{ marginBottom: 12 }}>
            <Col xs={24} sm={8}>
              <Card className="stat-card">
                <Statistic title="交易日" value={selected.trade_date} />
              </Card>
            </Col>
            <Col xs={24} sm={8}>
              <Card className="stat-card">
                <FieldTitle title="市场灯色" hint={GRADE_HINT} />
                <div style={{ marginTop: 6 }}>
                  <Tag color={gradeColor(selected.market_grade)} style={{ fontSize: 14, padding: '3px 10px' }}>
                    {selected.market_grade_label}
                  </Tag>
                </div>
              </Card>
            </Col>
            <Col xs={24} sm={8}>
              <Card className="stat-card">
                <FieldTitle title="市场波动" hint={VOLATILITY_HINT} />
                <div style={{ marginTop: 6 }}>
                  <Tag
                    color={volatilityColor(selected.volatility_regime ?? 'uncomputed')}
                    style={{ fontSize: 14, padding: '3px 10px' }}
                  >
                    {selected.volatility_regime_label}
                  </Tag>
                  {selected.vol_percentile != null && (
                    <Text type="secondary" style={{ marginLeft: 8 }}>
                      分位 {(selected.vol_percentile * 100).toFixed(1)}%
                    </Text>
                  )}
                </div>
              </Card>
            </Col>
          </Row>

          <Card className="panel-card" title={`目标持仓（${selected.holdings.length} 只）`}>
            <Paragraph type="secondary" style={{ marginTop: 0 }}>
              权重合计 {selected.holdings.reduce((s, h) => s + h.weight, 0).toFixed(4)}，
              参考资金下按权重换算目标股数，次日早盘提交委托。
              {selected.rebalance?.executed
                ? ` 本批目标已于 ${selected.rebalance.executed_at ?? selected.rebalance.execution_date} 执行。`
                : ' 尚无执行记录（未到执行日或当日任务未运行）。'}
            </Paragraph>
            {selected.holdings.length > 0 ? (
              <Table
                rowKey="code"
                columns={columns}
                dataSource={selected.holdings}
                pagination={false}
                size="middle"
              />
            ) : (
              <Empty description="该交易日目标持仓为空（空仓）" />
            )}
          </Card>
        </>
      ) : (
        <Card className="panel-card"><Empty description="暂无快照" /></Card>
      )}

      <div style={{ marginTop: 16 }}>
        <PerformanceCard variant="shadow" />
      </div>
    </div>
  )
}
