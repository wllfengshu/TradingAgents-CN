/**
 * 后端订单/委托/成交时间统一写上海 ISO(+08:00)；job 等其它模块仍是 UTC ISO。
 * 这里固定按 Asia/Shanghai 渲染成 "YYYY-MM-DD HH:mm:ss"，不依赖浏览器本地时区——
 * 2026-12-09 用户反馈"订单模块时间隔了 8 小时"，当时靠浏览器在东八区补正，
 * 一旦浏览器不在东八区就会显示错；2026-12-18 改为后端写上海时间、前端按上海时区读。
 * 纯日期（如 trade_date="2026-12-09"，没有 "T"）原样返回，不做时区转换。
 * 解析失败也原样返回，不让页面因为脏数据崩掉。
 */
/** 上海自然日 YYYY-MM-DD，供「今日订单」快捷筛选与后端 trade_date 对齐。 */
export function shanghaiToday(): string {
  const parts = new Intl.DateTimeFormat('en-US', {
    timeZone: 'Asia/Shanghai',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
  }).formatToParts(new Date())
  const get = (type: string) => parts.find((p) => p.type === type)?.value ?? ''
  return `${get('year')}-${get('month')}-${get('day')}`
}

export function formatDateTime(value?: string | null): string {
  if (!value) return ''
  if (!value.includes('T')) return value
  const d = new Date(value)
  if (Number.isNaN(d.getTime())) return value
  const parts = new Intl.DateTimeFormat('zh-CN', {
    timeZone: 'Asia/Shanghai',
    hourCycle: 'h23',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  }).formatToParts(d)
  const get = (type: string) => parts.find((p) => p.type === type)?.value ?? ''
  return `${get('year')}-${get('month')}-${get('day')} ${get('hour')}:${get('minute')}:${get('second')}`
}
