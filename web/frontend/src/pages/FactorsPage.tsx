import { useEffect, useMemo, useState } from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import {
  Alert,
  Button,
  Card,
  Col,
  Empty,
  Flex,
  Form,
  Input,
  Modal,
  Row,
  Space,
  Statistic,
  Tag,
  Typography,
  message,
} from 'antd'
import {
  ExperimentOutlined,
  PlusOutlined,
  SaveOutlined,
  SearchOutlined,
} from '@ant-design/icons'
import { api, type ActiveFactors, type FactorMeta } from '../api'
import FactorPicker, {
  LIBRARY_LAYER_LABEL,
  LIBRARY_LAYERS,
  LAYER_LABEL,
  LAYERS,
  type LibraryLayer,
  type ScoringLayer,
  cloneActive,
  countFactors,
  emptyActive,
  flattenLayerEntries,
  layerWeightSum,
} from '../components/FactorPicker'
import RangeUniverseControls, {
  type UniverseMode,
  UNIVERSE_OPTIONS,
  validateRange,
} from '../components/RangeUniverseControls'

const { Title, Paragraph, Text } = Typography

export default function FactorsPage() {
  const nav = useNavigate()
  const [params] = useSearchParams()
  const editId = params.get('id') || ''
  const composeMode = params.get('compose') === '1' || !!editId

  const [catalog, setCatalog] = useState<FactorMeta[]>([])
  const [active, setActive] = useState<ActiveFactors>(emptyActive())
  const [layer, setLayer] = useState<ScoringLayer>('sector')
  const [libLayer, setLibLayer] = useState<LibraryLayer | 'all'>('all')
  const [query, setQuery] = useState('')
  const [name, setName] = useState('我的策略')
  const [description, setDescription] = useState('')
  const [start, setStart] = useState('2024-01-01')
  const [end, setEnd] = useState('2024-12-31')
  const [universeMode, setUniverseMode] = useState<UniverseMode>('funnel')
  const [strategyId, setStrategyId] = useState(editId)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [saveOpen, setSaveOpen] = useState(false)
  const [saveFormError, setSaveFormError] = useState('')
  const [evalBusyField, setEvalBusyField] = useState('')
  const [evalTarget, setEvalTarget] = useState<FactorMeta | null>(null)
  const [evalStart, setEvalStart] = useState('2024-01-01')
  const [evalEnd, setEvalEnd] = useState('2024-12-31')
  const [evalUniverse, setEvalUniverse] = useState<UniverseMode>('funnel')
  const [evalFormError, setEvalFormError] = useState('')

  useEffect(() => {
    void (async () => {
      try {
        const c = await api.factorCatalog(false)
        setCatalog(c.items)
      } catch (e) {
        setError(e instanceof Error ? e.message : String(e))
        return
      }
      try {
        if (editId) {
          const s = await api.getStrategy(editId)
          setStrategyId(s.id)
          setName(s.name)
          setDescription(s.description || '')
          setActive(cloneActive(s.params?.active_factors || emptyActive()))
          const bt = (s.params?.backtest || {}) as Record<string, unknown>
          if (bt.start_date) setStart(String(bt.start_date))
          if (bt.end_date) setEnd(String(bt.end_date))
          const mode = (bt.universe_mode || s.params?.universe_mode) as string | undefined
          if (mode && UNIVERSE_OPTIONS.some((o) => o.value === mode)) {
            setUniverseMode(mode as UniverseMode)
          } else {
            setUniverseMode('funnel')
          }
        } else if (composeMode) {
          const t = await api.defaultTemplate()
          setActive(cloneActive(t.active_factors || emptyActive()))
          setName(String(t.strategy_name || '我的策略'))
          setDescription(String(t.description || ''))
          const bt = t.backtest || {}
          if (bt.start_date) setStart(String(bt.start_date))
          if (bt.end_date) setEnd(String(bt.end_date))
          setUniverseMode('funnel')
        }
      } catch (e) {
        setError(e instanceof Error ? e.message : String(e))
      }
    })()
  }, [editId, composeMode])

  const nameByField = useMemo(() => {
    const m = new Map<string, string>()
    for (const x of catalog) m.set(x.field, x.name_cn)
    return m
  }, [catalog])

  const layerCounts = useMemo(() => {
    const counts: Record<string, number> = { all: catalog.length }
    for (const l of LIBRARY_LAYERS) counts[l] = 0
    for (const x of catalog) {
      if (x.layer in counts) counts[x.layer] += 1
    }
    return counts
  }, [catalog])

  const libraryRows = useMemo(() => {
    const q = query.trim().toLowerCase()
    return catalog.filter((x) => {
      if (libLayer !== 'all' && x.layer !== libLayer) return false
      if (!q) return true
      const hay = [x.name_cn, x.name_en, x.field, x.definition, x.layer]
        .filter(Boolean)
        .join(' ')
        .toLowerCase()
      return hay.includes(q)
    })
  }, [catalog, libLayer, query])

  const factorCount = countFactors(active)
  const missingLayers = LAYERS.filter((l) => layerWeightSum(active, l) <= 0)
  const canOpenSave = !busy && factorCount > 0
  const canSubmitSave = canOpenSave && !!name.trim()

  function openSaveDialog() {
    if (factorCount < 1) {
      setError('至少选择一个因子后再保存')
      return
    }
    setSaveFormError('')
    setError('')
    setSaveOpen(true)
  }

  async function save(andBacktest: boolean) {
    if (factorCount < 1) {
      setSaveFormError('至少选择一个因子后再保存')
      return
    }
    if (!name.trim()) {
      setSaveFormError('请填写策略名')
      return
    }
    const rangeErr = validateRange(start, end)
    if (andBacktest && rangeErr) {
      setSaveFormError(rangeErr)
      return
    }
    setBusy(true)
    setError('')
    setSaveFormError('')
    try {
      const body = {
        name: name.trim(),
        description,
        active_factors: active,
        backtest: { start_date: start, end_date: end, universe_mode: universeMode },
      }
      let id = strategyId
      if (id) await api.updateStrategy(id, body)
      else {
        const created = await api.createStrategy(body)
        id = created.id
        setStrategyId(id)
      }
      setSaveOpen(false)
      message.success(andBacktest ? '已保存并提交回测' : '策略已保存')
      if (!andBacktest) {
        nav(`/research/strategies/${id}`)
        return
      }
      const bt = await api.runBacktest(id, {
        start_date: start,
        end_date: end,
        use_precomputed: true,
        universe_mode: universeMode,
      })
      nav(`/research/backtests/${bt.backtest_id}`)
    } catch (e) {
      setSaveFormError(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy(false)
    }
  }

  function openEvalDialog(meta: FactorMeta) {
    if (meta.layer === 'market' || meta.eval === false) {
      setError('该因子不支持横截面 IC 测评')
      return
    }
    setEvalTarget(meta)
    setEvalStart(start)
    setEvalEnd(end)
    setEvalUniverse(universeMode)
    setEvalFormError('')
    setError('')
  }

  async function confirmEval() {
    if (!evalTarget) return
    const rangeErr = validateRange(evalStart, evalEnd)
    if (rangeErr) {
      setEvalFormError(rangeErr)
      return
    }
    setEvalBusyField(evalTarget.field)
    setEvalFormError('')
    setError('')
    try {
      const res = await api.triggerData('factor_eval', {
        layer: evalTarget.layer,
        field: evalTarget.field,
        start: evalStart,
        end: evalEnd,
        period: 5,
        plot: true,
        universe_mode: evalUniverse,
      })
      setStart(evalStart)
      setEnd(evalEnd)
      setUniverseMode(evalUniverse)
      const modeLabel = UNIVERSE_OPTIONS.find((o) => o.value === evalUniverse)?.label || evalUniverse
      message.success(
        `已提交测评 ${evalTarget.name_cn} · ${evalStart}~${evalEnd} · ${modeLabel} · job ${res.job_id}`,
      )
      setEvalTarget(null)
    } catch (e) {
      setEvalFormError(e instanceof Error ? e.message : String(e))
    } finally {
      setEvalBusyField('')
    }
  }

  return (
    <div className="page-stack">
      <div className="page-hero">
        <div>
          <Text type="secondary" className="page-kicker">
            研究
          </Text>
          <Title level={2} style={{ margin: '4px 0 8px' }}>
            因子库
          </Title>
          <Paragraph type="secondary" style={{ marginBottom: 0, maxWidth: 560 }}>
            {composeMode
              ? '按层挑选因子并保存为策略。风格由市场状态驱动，不再区分动量/反转。'
              : '浏览全部登记因子，查看定义，可发起单因子测评。'}
          </Paragraph>
        </div>
        <Space wrap>
          <Button onClick={() => nav('/research/strategies')}>策略库</Button>
          {!composeMode ? (
            <Button type="primary" icon={<PlusOutlined />} onClick={() => nav('/research/factors?compose=1')}>
              组合选股因子
            </Button>
          ) : (
            <Button type="primary" icon={<SaveOutlined />} disabled={!canOpenSave} onClick={openSaveDialog}>
              保存策略
            </Button>
          )}
        </Space>
      </div>

      {error && <Alert type="error" showIcon closable title={error} onClose={() => setError('')} />}

      {!composeMode && (
        <>
          <Row gutter={[12, 12]}>
            <Col xs={12} sm={8} md={4} lg={4}>
              <Card
                className={`stat-card clickable${libLayer === 'all' ? ' is-active' : ''}`}
                onClick={() => setLibLayer('all')}
              >
                <Statistic title="全部因子" value={layerCounts.all || 0} prefix={<ExperimentOutlined />} />
              </Card>
            </Col>
            {LIBRARY_LAYERS.map((l) => (
              <Col xs={12} sm={8} md={5} lg={5} key={l}>
                <Card
                  className={`stat-card clickable${libLayer === l ? ' is-active' : ''}`}
                  onClick={() => setLibLayer(l)}
                >
                  <Statistic title={LIBRARY_LAYER_LABEL[l]} value={layerCounts[l] || 0} />
                </Card>
              </Col>
            ))}
          </Row>

          <Card
            className="panel-card"
            title="因子目录"
            extra={
              <Input
                allowClear
                prefix={<SearchOutlined />}
                placeholder="搜索名称 / 字段 / 定义"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                style={{ width: 260 }}
              />
            }
          >
            <Space wrap style={{ marginBottom: 16 }}>
              <Tag.CheckableTag checked={libLayer === 'all'} onChange={() => setLibLayer('all')}>
                全部 · {layerCounts.all || 0}
              </Tag.CheckableTag>
              {LIBRARY_LAYERS.map((l) => (
                <Tag.CheckableTag
                  key={l}
                  checked={libLayer === l}
                  onChange={() => setLibLayer(l)}
                >
                  {LIBRARY_LAYER_LABEL[l]} · {layerCounts[l] || 0}
                </Tag.CheckableTag>
              ))}
            </Space>

            <div className="factor-lib-grid">
              {libraryRows.map((meta) => {
                const canEval = meta.eval !== false && meta.layer !== 'market'
                return (
                  <Card key={`${meta.layer}.${meta.field}`} className="factor-lib-item" size="small" hoverable>
                    <Flex justify="space-between" gap={12} align="flex-start">
                      <div style={{ minWidth: 0, flex: 1 }}>
                        <Space wrap size={6} style={{ marginBottom: 6 }}>
                          <Text strong>{meta.name_cn}</Text>
                          <Tag>{LIBRARY_LAYER_LABEL[meta.layer as LibraryLayer] || meta.layer}</Tag>
                          {meta.catalog === false && <Tag color="default">内部</Tag>}
                          <Tag color={meta.default_polarity === 'negative' ? 'orange' : 'green'}>
                            {meta.default_polarity === 'negative' ? '反向' : '正向'}
                          </Tag>
                        </Space>
                        <div>
                          <Text code style={{ fontSize: 12 }}>
                            {meta.field}
                          </Text>
                          {meta.name_en && (
                            <Text type="secondary" style={{ marginLeft: 8, fontSize: 12 }}>
                              {meta.name_en}
                            </Text>
                          )}
                        </div>
                        {meta.definition && (
                          <Paragraph type="secondary" ellipsis={{ rows: 2 }} style={{ margin: '8px 0 0' }}>
                            {meta.definition}
                          </Paragraph>
                        )}
                        {!!meta.inputs?.length && (
                          <Text type="secondary" style={{ fontSize: 12 }}>
                            输入 {meta.inputs.join(', ')}
                          </Text>
                        )}
                      </div>
                      <div>
                        {canEval ? (
                          <Button
                            size="small"
                            loading={evalBusyField === meta.field}
                            disabled={!!evalBusyField && evalBusyField !== meta.field}
                            onClick={() => openEvalDialog(meta)}
                          >
                            测评
                          </Button>
                        ) : (
                          <Text type="secondary" style={{ fontSize: 12 }}>
                            不可测评
                          </Text>
                        )}
                      </div>
                    </Flex>
                  </Card>
                )
              })}
            </div>
            {!libraryRows.length && <Empty description="无匹配因子" />}
          </Card>
        </>
      )}

      {composeMode && (
        <>
          <Card className="panel-card" title="已选摘要">
            <Paragraph type="secondary" style={{ marginTop: 0 }}>
              共 <Text strong>{factorCount}</Text> 个因子
              {missingLayers.length > 0 && (
                <>
                  {' '}
                  · 缺层 {missingLayers.map((l) => LAYER_LABEL[l]).join('、')}
                </>
              )}
            </Paragraph>
            <Row gutter={[12, 12]}>
              {LAYERS.map((l) => {
                const sum = layerWeightSum(active, l)
                const chips = flattenLayerEntries(active, l)
                return (
                  <Col xs={24} md={8} key={l}>
                    <Card size="small" className={sum <= 0 ? 'layer-empty' : undefined}>
                      <Flex justify="space-between" style={{ marginBottom: 8 }}>
                        <Text strong>{LAYER_LABEL[l]}</Text>
                        <Text type="secondary">Σ {sum.toFixed(2)}</Text>
                      </Flex>
                      {chips.length ? (
                        <Space size={[6, 6]} wrap>
                          {chips.map((e) => (
                            <Tag key={e.field}>{nameByField.get(e.field) || e.field}</Tag>
                          ))}
                        </Space>
                      ) : (
                        <Text type="secondary">未选</Text>
                      )}
                    </Card>
                  </Col>
                )
              })}
            </Row>
          </Card>

          <Card
            className="panel-card"
            title="选股因子"
            extra={<Text type="secondary">风格切换由市场状态驱动</Text>}
          >
            <FactorPicker
              catalog={catalog}
              active={active}
              layer={layer}
              onLayer={setLayer}
              onChange={setActive}
              catalogOnly
              onEval={openEvalDialog}
              evalBusyField={evalBusyField}
            />
          </Card>
        </>
      )}

      <Modal
        title="保存策略"
        open={saveOpen}
        onCancel={() => !busy && setSaveOpen(false)}
        footer={[
          <Button key="cancel" disabled={busy} onClick={() => setSaveOpen(false)}>
            取消
          </Button>,
          <Button key="save" disabled={!canSubmitSave || busy} loading={busy} onClick={() => void save(false)}>
            仅保存
          </Button>,
          <Button
            key="bt"
            type="primary"
            disabled={!canSubmitSave || busy}
            loading={busy}
            onClick={() => void save(true)}
          >
            保存并回测
          </Button>,
        ]}
      >
        <Paragraph type="secondary">
          当前组合 <Text code>{factorCount}</Text> 个因子
          {strategyId ? ' · 将更新已有策略' : ' · 新建策略'}
        </Paragraph>
        <Form layout="vertical">
          <Form.Item label="策略名" required>
            <Input value={name} onChange={(e) => setName(e.target.value)} autoFocus />
          </Form.Item>
          <Form.Item label="说明">
            <Input.TextArea
              rows={3}
              value={description}
              onChange={(e) => setDescription(e.target.value)}
            />
          </Form.Item>
          <Form.Item label="回测区间与宇宙">
            <RangeUniverseControls
              start={start}
              end={end}
              universeMode={universeMode}
              onStart={setStart}
              onEnd={setEnd}
              onUniverseMode={setUniverseMode}
              startLabel="开始日期"
              endLabel="结束日期"
            />
          </Form.Item>
        </Form>
        {saveFormError && <Alert type="error" showIcon title={saveFormError} />}
      </Modal>

      <Modal
        title="单因子测评"
        open={!!evalTarget}
        onCancel={() => !evalBusyField && setEvalTarget(null)}
        onOk={() => void confirmEval()}
        okText="开始测评"
        confirmLoading={!!evalBusyField}
        destroyOnHidden
      >
        {evalTarget && (
          <>
            <Paragraph>
              {evalTarget.name_cn}
              <Text code style={{ marginLeft: 8 }}>
                {evalTarget.layer}.{evalTarget.field}
              </Text>
            </Paragraph>
            <RangeUniverseControls
              start={evalStart}
              end={evalEnd}
              universeMode={evalUniverse}
              onStart={setEvalStart}
              onEnd={setEvalEnd}
              onUniverseMode={setEvalUniverse}
              startLabel="测评开始"
              endLabel="测评结束"
            />
            {evalFormError && (
              <Alert type="error" showIcon style={{ marginTop: 12 }} title={evalFormError} />
            )}
          </>
        )}
      </Modal>
    </div>
  )
}
