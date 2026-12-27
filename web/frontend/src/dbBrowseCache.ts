import type { DbStatus, DbTable } from './api'

export type DbBrowseCache = {
  status: DbStatus | null
  tables: DbTable[]
  selected: string
  code: string
  start: string
  end: string
  advanced: boolean
  filterJson: string
  page: number
  rows: Record<string, unknown>[]
  fields: string[]
  total: number
}

const KEY = 'zstock.dbBrowse.v1'

const memory: { current: DbBrowseCache | null } = { current: null }

function empty(): DbBrowseCache {
  return {
    status: null,
    tables: [],
    selected: '',
    code: '',
    start: '',
    end: '',
    advanced: false,
    filterJson: '',
    page: 1,
    rows: [],
    fields: [],
    total: 0,
  }
}

export function loadDbBrowseCache(): DbBrowseCache {
  if (memory.current) return { ...memory.current, tables: [...memory.current.tables], rows: [...memory.current.rows], fields: [...memory.current.fields] }
  try {
    const raw = sessionStorage.getItem(KEY)
    if (raw) {
      const parsed = JSON.parse(raw) as DbBrowseCache
      memory.current = { ...empty(), ...parsed }
      return loadDbBrowseCache()
    }
  } catch {
    /* ignore */
  }
  memory.current = empty()
  return loadDbBrowseCache()
}

export function saveDbBrowseCache(patch: Partial<DbBrowseCache>) {
  const next = { ...(memory.current || empty()), ...patch }
  memory.current = next
  try {
    sessionStorage.setItem(
      KEY,
      JSON.stringify({
        ...next,
        // keep query rows for back-nav, but cap size
        rows: next.rows.slice(0, 50),
      }),
    )
  } catch {
    /* quota / private mode */
  }
}
