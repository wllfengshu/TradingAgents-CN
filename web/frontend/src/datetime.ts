/**
 * 后端把时间戳按 UTC 存/传（`datetime.now(timezone.utc).isoformat()`），
 * 字符串里带 `+00:00`/`Z`。各页面之前直接把这串原文显示出来，没有转成
 * 浏览器本地时区，北京用户看到的是 UTC 时间，正好慢 8 小时
 * （2026-12-09 用户反馈："订单"模块里的时间隔了8小时）。
 *
 * 这个函数统一把 ISO 时间串转成本地时区的 "YYYY-MM-DD HH:mm:ss"。
 * 纯日期（如 trade_date="2026-12-09"，没有 "T"）原样返回，不应该被当成
 * 某个时刻去做时区转换。解析失败也原样返回，不让页面因为脏数据崩掉。
 */
export function formatDateTime(value?: string | null): string {
  if (!value) return ''
  if (!value.includes('T')) return value // 纯日期，没有时间部分，不转时区
  const d = new Date(value)
  if (Number.isNaN(d.getTime())) return value
  const pad = (n: number) => String(n).padStart(2, '0')
  return (
    `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ` +
    `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
  )
}
