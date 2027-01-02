import { useEffect, useMemo, useState } from 'react'
import { Link, NavLink, Outlet, useLocation, useNavigate } from 'react-router-dom'
import { Breadcrumb, Button, Layout as AntLayout, Menu, Typography, theme } from 'antd'
import {
  AlertOutlined,
  ApartmentOutlined,
  AppstoreOutlined,
  CloudServerOutlined,
  DatabaseOutlined,
  ExperimentOutlined,
  FundProjectionScreenOutlined,
  PieChartOutlined,
  ScheduleOutlined,
  ShoppingCartOutlined,
} from '@ant-design/icons'
import type { MenuProps } from 'antd'
import JobToast from './JobToast'
import { api } from '../api'

const { Sider, Header, Content } = AntLayout

type MenuItem = Required<MenuProps>['items'][number]

function crumbItems(path: string) {
  if (path === '/') return [{ title: '工作台' }]
  if (path.startsWith('/research/factors'))
    return [{ title: <Link to="/research/factors">研究</Link> }, { title: '因子库' }]
  if (path.startsWith('/research/strategies'))
    return [{ title: <Link to="/research/strategies">研究</Link> }, { title: '策略库' }]
  if (path.startsWith('/research/backtests'))
    return [{ title: <Link to="/research/strategies">研究</Link> }, { title: '回测结果' }]
  if (path.startsWith('/ops/sources'))
    return [{ title: <Link to="/ops/sources">运维</Link> }, { title: '数据源' }]
  if (path.startsWith('/ops/data'))
    return [{ title: <Link to="/ops/data">运维</Link> }, { title: '数据管理' }]
  if (path.startsWith('/ops/jobs'))
    return [{ title: <Link to="/ops/jobs">运维</Link> }, { title: '任务与夜跑' }]
  if (path.startsWith('/ops/params'))
    return [{ title: <Link to="/ops/params">运维</Link> }, { title: '生产参数' }]
  if (path.startsWith('/trade/shadow'))
    return [{ title: <Link to="/trade/orders">交易</Link> }, { title: '影子账' }]
  if (path.startsWith('/trade'))
    return [{ title: <Link to="/trade/orders">交易</Link> }, { title: '订单' }]
  if (path.startsWith('/monitor')) return [{ title: '监控' }, { title: '监控与告警' }]
  return [{ title: 'ZStock' }]
}

function selectedKey(path: string): string {
  if (path === '/') return '/'
  if (path.startsWith('/research/factors') || path.startsWith('/research/studio'))
    return '/research/factors'
  if (path.startsWith('/research/strategies') || path.startsWith('/research/backtests'))
    return '/research/strategies'
  if (path.startsWith('/ops/sources')) return '/ops/sources'
  if (path.startsWith('/ops/data')) return '/ops/data'
  if (path.startsWith('/ops/jobs')) return '/ops/jobs'
  if (path.startsWith('/ops/params')) return '/ops/params'
  if (path.startsWith('/trade/shadow')) return '/trade/shadow'
  if (path.startsWith('/trade')) return '/trade/orders'
  if (path.startsWith('/monitor')) return '/monitor'
  return path
}

export default function Layout() {
  const path = useLocation().pathname
  const nav = useNavigate()
  const { token } = theme.useToken()
  const [collapsed, setCollapsed] = useState(false)
  const [loginRequired, setLoginRequired] = useState(false)

  useEffect(() => {
    void api.authStatus().then((status) => setLoginRequired(status.login_required)).catch(() => {
      setLoginRequired(false)
    })
  }, [])

  const items: MenuItem[] = useMemo(
    () => [
      {
        key: '/',
        icon: <AppstoreOutlined />,
        label: '工作台',
      },
      {
        type: 'group',
        label: '研究',
        children: [
          {
            key: '/research/factors',
            icon: <ExperimentOutlined />,
            label: '因子库',
          },
          {
            key: '/research/strategies',
            icon: <ApartmentOutlined />,
            label: '策略库',
          },
        ],
      },
      {
        type: 'group',
        label: '运维',
        children: [
          {
            key: '/ops/sources',
            icon: <CloudServerOutlined />,
            label: '数据源',
          },
          {
            key: '/ops/data',
            icon: <DatabaseOutlined />,
            label: '数据管理',
          },
          {
            key: '/ops/jobs',
            icon: <ScheduleOutlined />,
            label: '任务与夜跑',
          },
          {
            key: '/ops/params',
            icon: <DatabaseOutlined />,
            label: '生产参数',
          },
        ],
      },
      {
        type: 'group',
        label: '监控',
        children: [
          {
            key: '/monitor',
            icon: <AlertOutlined />,
            label: '监控与告警',
          },
        ],
      },
      {
        type: 'group',
        label: '交易',
        children: [
          {
            key: '/trade/shadow',
            icon: <PieChartOutlined />,
            label: '影子账',
          },
          {
            key: '/trade/orders',
            icon: <ShoppingCartOutlined />,
            label: '订单',
          },
        ],
      },
    ],
    [],
  )

  return (
    <AntLayout className="zs-shell">
      <Sider
        collapsible
        collapsed={collapsed}
        onCollapse={setCollapsed}
        width={232}
        className="zs-sider"
        theme="light"
      >
        <NavLink to="/" className="zs-brand" end>
          <span className="zs-brand-mark">
            <FundProjectionScreenOutlined />
          </span>
          {!collapsed && (
            <span className="zs-brand-text">
              <Typography.Text strong style={{ color: token.colorTextHeading, fontSize: 17 }}>
                ZStock
              </Typography.Text>
              <Typography.Text type="secondary" style={{ fontSize: 11, display: 'block', marginTop: -2 }}>
                量化研究台
              </Typography.Text>
            </span>
          )}
        </NavLink>
        <Menu
          mode="inline"
          selectedKeys={[selectedKey(path)]}
          items={items}
          onClick={({ key }) => nav(key)}
          className="zs-menu"
        />
      </Sider>

      <AntLayout>
        <Header className="zs-header">
          <Breadcrumb items={crumbItems(path)} />
          <span className="zs-header-actions">
            <Typography.Text type="secondary" className="zs-header-hint">
              研究 · 回测 · 执行
            </Typography.Text>
            {loginRequired ? (
              <Button
                size="small"
                onClick={async () => {
                  await api.logout()
                  window.dispatchEvent(new Event('zstock-auth-required'))
                }}
              >
                退出
              </Button>
            ) : null}
          </span>
        </Header>
        <Content className="zs-content">
          <Outlet />
        </Content>
      </AntLayout>
      <JobToast />
    </AntLayout>
  )
}
