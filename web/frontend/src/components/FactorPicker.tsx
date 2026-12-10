import { useMemo } from 'react'
import { Button, Checkbox, Empty, InputNumber, Select, Space, Tabs, Typography } from 'antd'
import type { ActiveFactors, FactorEntry, FactorMeta } from '../api'

/** 策略打分层（不含 market 时序状态） */
export const LAYERS = ['sector', 'dragon', 'force'] as const
export type ScoringLayer = (typeof LAYERS)[number]

export const LAYER_LABEL: Record<ScoringLayer, string> = {
  sector: '板块',
  dragon: '龙头',
  force: '合力',
}

export const LIBRARY_LAYERS = ['sector', 'dragon', 'force', 'market', 'etf', 'low'] as const
export type LibraryLayer = (typeof LIBRARY_LAYERS)[number]

export const LIBRARY_LAYER_LABEL: Record<LibraryLayer, string> = {
  sector: '板块',
  dragon: '龙头',
  force: '合力',
  market: '市场',
  etf: 'ETF',
  low: '低波',
}

/** 横截面 IC 测评只覆盖板块 / 龙头 / 合力。市场、ETF、低波是序列算子。 */
export function canCrossSectionEval(meta: { layer: string; eval?: boolean }) {
  return meta.eval !== false && meta.layer !== 'market' && meta.layer !== 'etf' && meta.layer !== 'low'
}

/** 展平：同层取 momentum（缺则 reversal），按 field 去重 */
export function flattenLayerEntries(
  src: ActiveFactors | undefined,
  layer: ScoringLayer,
): FactorEntry[] {
  const layerCfg = src?.[layer]
  if (!layerCfg || typeof layerCfg !== 'object') return []
  const preferred = Array.isArray(layerCfg.momentum) ? layerCfg.momentum : []
  const fallback = Array.isArray(layerCfg.reversal) ? layerCfg.reversal : []
  const raw = preferred.length ? preferred : fallback
  const seen = new Set<string>()
  const out: FactorEntry[] = []
  for (const e of raw) {
    if (!e?.field || seen.has(e.field)) continue
    seen.add(e.field)
    out.push({
      field: e.field,
      weight: Number(e.weight) || 0,
      polarity: e.polarity || 'positive',
    })
  }
  return out
}

/** 写回 zstock：同一组因子镜像到 momentum / reversal */
export function toZstockActiveFactors(
  flat: Record<ScoringLayer, FactorEntry[]>,
  profiles?: unknown,
): ActiveFactors {
  const out: ActiveFactors = {}
  for (const layer of LAYERS) {
    const entries = (flat[layer] || []).map((e) => ({
      field: e.field,
      weight: Number(e.weight) || 0,
      polarity: e.polarity || 'positive',
    }))
    out[layer] = {
      momentum: entries.map((e) => ({ ...e })),
      reversal: entries.map((e) => ({ ...e })),
    }
  }
  if (profiles !== undefined) out.profiles = profiles
  return out
}

export function emptyActive(): ActiveFactors {
  return toZstockActiveFactors({ sector: [], dragon: [], force: [] })
}

export function cloneActive(src: ActiveFactors): ActiveFactors {
  const flat = {
    sector: flattenLayerEntries(src, 'sector'),
    dragon: flattenLayerEntries(src, 'dragon'),
    force: flattenLayerEntries(src, 'force'),
  }
  return toZstockActiveFactors(flat, src.profiles)
}

export function countFactors(active: ActiveFactors): number {
  let n = 0
  for (const layer of LAYERS) n += flattenLayerEntries(active, layer).length
  return n
}

export function layerWeightSum(active: ActiveFactors, layer: ScoringLayer): number {
  return flattenLayerEntries(active, layer).reduce((s, e) => s + (Number(e.weight) || 0), 0)
}

type Props = {
  catalog: FactorMeta[]
  active: ActiveFactors
  layer: ScoringLayer
  onLayer: (l: ScoringLayer) => void
  onChange: (next: ActiveFactors) => void
  catalogOnly?: boolean
  onEval?: (meta: FactorMeta) => void
  evalBusyField?: string
}

export default function FactorPicker({
  catalog,
  active,
  layer,
  onLayer,
  onChange,
  catalogOnly = true,
  onEval,
  evalBusyField,
}: Props) {
  const layerCatalog = useMemo(() => {
    return catalog.filter((x) => {
      if (x.layer !== layer) return false
      if (catalogOnly && x.catalog === false) return false
      return true
    })
  }, [catalog, layer, catalogOnly])

  const selectedMap = useMemo(() => {
    const map = new Map<string, FactorEntry>()
    for (const e of flattenLayerEntries(active, layer)) map.set(e.field, e)
    return map
  }, [active, layer])

  function writeLayer(entries: FactorEntry[]) {
    const flat = {
      sector: flattenLayerEntries(active, 'sector'),
      dragon: flattenLayerEntries(active, 'dragon'),
      force: flattenLayerEntries(active, 'force'),
    }
    flat[layer] = entries
    onChange(toZstockActiveFactors(flat, active.profiles))
  }

  function toggle(meta: FactorMeta, on: boolean) {
    const list = [...flattenLayerEntries(active, layer)]
    const idx = list.findIndex((x) => x.field === meta.field)
    if (on && idx < 0) {
      list.push({
        field: meta.field,
        weight: 0.2,
        polarity: meta.default_polarity || 'positive',
      })
    } else if (!on && idx >= 0) {
      list.splice(idx, 1)
    }
    writeLayer(list)
  }

  function patchEntry(field: string, patch: Partial<FactorEntry>) {
    writeLayer(
      flattenLayerEntries(active, layer).map((e) => (e.field === field ? { ...e, ...patch } : e)),
    )
  }

  return (
    <div className="factor-picker">
      <Tabs
        activeKey={layer}
        onChange={(k) => onLayer(k as ScoringLayer)}
        items={LAYERS.map((l) => ({
          key: l,
          label: `${LAYER_LABEL[l]} · ${flattenLayerEntries(active, l).length}`,
        }))}
      />

      <div className="factor-picker-list">
        {layerCatalog.map((meta) => {
          const sel = selectedMap.get(meta.field)
          const on = !!sel
          return (
            <div className={`factor-row${on ? ' is-on' : ''}`} key={meta.field}>
              <Checkbox checked={on} onChange={(e) => toggle(meta, e.target.checked)} />
              <div className="factor-row-body">
                <Space size={8} wrap>
                  <Typography.Text strong>{meta.name_cn}</Typography.Text>
                  <Typography.Text type="secondary" code style={{ fontSize: 12 }}>
                    {meta.field}
                  </Typography.Text>
                </Space>
                {meta.definition && (
                  <Typography.Paragraph type="secondary" ellipsis={{ rows: 2 }} style={{ margin: '4px 0 0' }}>
                    {meta.definition}
                  </Typography.Paragraph>
                )}
              </div>
              <InputNumber
                size="small"
                step={0.01}
                min={0}
                disabled={!on}
                value={sel?.weight}
                onChange={(v) => patchEntry(meta.field, { weight: Number(v) || 0 })}
                style={{ width: 84 }}
              />
              <Select
                size="small"
                disabled={!on}
                value={sel?.polarity || meta.default_polarity}
                onChange={(v) => patchEntry(meta.field, { polarity: v })}
                options={[
                  { value: 'positive', label: '正向' },
                  { value: 'negative', label: '反向' },
                ]}
                style={{ width: 96 }}
              />
              {onEval && canCrossSectionEval(meta) && (
                <Button
                  size="small"
                  loading={evalBusyField === meta.field}
                  disabled={!!evalBusyField && evalBusyField !== meta.field}
                  onClick={() => onEval(meta)}
                >
                  测评
                </Button>
              )}
            </div>
          )
        })}
        {!layerCatalog.length && <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="该层暂无因子" />}
      </div>
    </div>
  )
}
