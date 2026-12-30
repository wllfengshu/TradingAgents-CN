import type { ThemeConfig } from 'antd'

/** ZStock 控制台主题：浅色、冷静、交易台风格 */
export const zstockTheme: ThemeConfig = {
  token: {
    colorPrimary: '#111827',
    colorInfo: '#2563eb',
    colorSuccess: '#059669',
    colorWarning: '#d97706',
    colorError: '#dc2626',
    colorText: '#3f3f46',
    colorTextHeading: '#09090b',
    colorTextSecondary: '#71717a',
    colorBorder: '#e4e4e7',
    colorBorderSecondary: '#f4f4f5',
    colorBgLayout: '#f4f4f5',
    colorBgContainer: '#ffffff',
    colorBgElevated: '#ffffff',
    borderRadius: 10,
    borderRadiusLG: 14,
    borderRadiusSM: 8,
    fontFamily:
      '"Segoe UI", "PingFang SC", "Microsoft YaHei", "Noto Sans SC", ui-sans-serif, system-ui, sans-serif',
    fontSize: 14,
    controlHeight: 36,
    controlHeightLG: 40,
    controlHeightSM: 30,
    boxShadow:
      '0 1px 2px rgba(15, 23, 42, 0.04), 0 0 0 1px rgba(15, 23, 42, 0.03)',
    boxShadowSecondary:
      '0 10px 30px rgba(15, 23, 42, 0.08), 0 0 0 1px rgba(15, 23, 42, 0.04)',
  },
  components: {
    Layout: {
      siderBg: '#fafafa',
      headerBg: 'rgba(255,255,255,0.86)',
      bodyBg: '#f4f4f5',
      triggerBg: '#111827',
      triggerHeight: 24,
    },
    Menu: {
      itemBg: 'transparent',
      itemSelectedBg: '#ffffff',
      itemSelectedColor: '#09090b',
      itemHoverBg: 'rgba(255,255,255,0.9)',
      itemHoverColor: '#09090b',
      itemColor: '#71717a',
      itemBorderRadius: 10,
      itemMarginInline: 6,
      itemHeight: 32,
      iconSize: 15,
      activeBarBorderWidth: 0,
      groupTitleColor: '#94a3b8',
      groupTitleFontSize: 11,
      groupTitleLineHeight: '14px',
    },
    Button: {
      primaryShadow: 'none',
      defaultShadow: 'none',
      fontWeight: 560,
      controlHeight: 36,
    },
    Card: {
      paddingLG: 20,
      headerFontSize: 15,
      borderRadiusLG: 14,
      colorBgContainer: '#ffffff',
    },
    Table: {
      headerBg: '#fafafa',
      headerColor: '#71717a',
      rowHoverBg: '#f8fafc',
      borderColor: '#f1f5f9',
      headerBorderRadius: 10,
    },
    Tabs: {
      itemSelectedColor: '#09090b',
      inkBarColor: '#111827',
      itemColor: '#71717a',
      titleFontSize: 14,
    },
    Tag: {
      borderRadiusSM: 999,
      defaultBg: '#f4f4f5',
      defaultColor: '#52525b',
    },
    Modal: {
      borderRadiusLG: 16,
      titleFontSize: 17,
    },
    Input: {
      activeBorderColor: '#a1a1aa',
      hoverBorderColor: '#a1a1aa',
      activeShadow: '0 0 0 3px rgba(9, 9, 11, 0.06)',
    },
    Select: {
      optionSelectedBg: '#f4f4f5',
    },
    Alert: {
      borderRadiusLG: 12,
    },
  },
}
