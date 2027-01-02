import { useEffect, useState } from 'react'
import { Alert, Card, Descriptions, Tag, Typography } from 'antd'
import { api } from '../api'

const { Title, Paragraph, Text } = Typography

export default function ParamsPage() {
  const [data, setData] = useState<Awaited<ReturnType<typeof api.productionParams>> | null>(null)
  const [error, setError] = useState('')

  useEffect(() => {
    void api
      .productionParams()
      .then(setData)
      .catch((e) => setError(e instanceof Error ? e.message : String(e)))
  }, [])

  const book = data?.book_regime
  const brake = book?.volatility_brake

  return (
    <div className="page-stack">
      <div>
        <Title level={3}>生产参数</Title>
        <Paragraph type="secondary">只读。这里展示当前真正生效的策略参数，不能在页面上修改。</Paragraph>
      </div>
      {error && <Alert type="error" showIcon title={error} />}
      {data && (
        <>
          <Card className="panel-card" title="版本">
            <Descriptions column={1} size="small">
              <Descriptions.Item label="策略">{data.strategy_name || '—'}</Descriptions.Item>
              <Descriptions.Item label="版本">{data.version || '—'}</Descriptions.Item>
              <Descriptions.Item label="说明">{data.description || '—'}</Descriptions.Item>
            </Descriptions>
          </Card>
          <Card className="panel-card" title="灯与仓位">
            <Descriptions column={1} size="small">
              <Descriptions.Item label="黄灯风险仓系数 yellow_risk_scale（黄灯时股票和行业 ETF 共用的缩放）">
                {book?.yellow_risk_scale ?? '—'}
              </Descriptions.Item>
              <Descriptions.Item label="30年国债 bond30_code">{book?.bond30_code || '—'}</Descriptions.Item>
              <Descriptions.Item label="10年国债 bond_code">{book?.bond_code || '—'}</Descriptions.Item>
              <Descriptions.Item label="黄金 gold_code">{book?.gold_code || '—'}</Descriptions.Item>
              <Descriptions.Item label="低波权重">
                30年国债 {book?.low_vol_bond30_weight ?? '—'} · 10年国债 {book?.low_vol_bond10_weight ?? '—'} · 黄金档{' '}
                {book?.low_vol_sleeve_weight ?? '—'}
              </Descriptions.Item>
              <Descriptions.Item label="行业 ETF 池">
                {(book?.industry_etfs || []).map((code) => (
                  <Tag key={code}>{code}</Tag>
                ))}
              </Descriptions.Item>
            </Descriptions>
          </Card>
          <Card className="panel-card" title="波动三档">
            <Descriptions column={1} size="small">
              <Descriptions.Item label="启用">{brake?.enabled ? '是' : '否'}</Descriptions.Item>
              <Descriptions.Item label="低波上限 regime_low_max（波动分位不高于此值视为低波）">
                {brake?.regime_low_max ?? '—'}
              </Descriptions.Item>
              <Descriptions.Item label="高波下限 regime_high_min（波动分位不低于此值视为高波）">
                {brake?.regime_high_min ?? '—'}
              </Descriptions.Item>
              <Descriptions.Item label="三档系数">
                低波 {brake?.low_regime_scale ?? '—'} · 常态 {brake?.normal_regime_scale ?? '—'} · 高波{' '}
                {brake?.high_regime_scale ?? '—'}
              </Descriptions.Item>
              <Descriptions.Item label="确认天数 confirm_days（连续多少个交易日指向新档才切换）">
                {brake?.confirm_days ?? '—'}
              </Descriptions.Item>
            </Descriptions>
          </Card>
          <Text type="secondary">{data.note}</Text>
        </>
      )}
    </div>
  )
}
