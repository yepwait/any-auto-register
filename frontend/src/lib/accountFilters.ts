const STATUS_FILTER_OPTIONS = [
  { value: 'registered', label: '已注册' },
  { value: 'trial', label: '试用中' },
  { value: 'subscribed', label: '已订阅' },
  { value: 'expired', label: '已过期' },
  { value: 'invalid', label: '已失效' },
  { value: 'deleted', label: '已删除/停用' },
]

const PLUS_TRIAL_FILTERS = [
  { value: 'team_active', label: 'Team/Enterprise 已生效' },
  { value: 'team_inactive', label: 'Team/Enterprise 已停用' },
  { value: 'trial_eligible', label: '可领首月免费' },
  { value: 'plus_active', label: 'Plus 生效中' },
  { value: 'free', label: 'Free' },
  { value: 'banned', label: '封号' },
  { value: 'token_invalid', label: '凭证失效' },
  { value: 'unchecked', label: '未检测' },
]

const TWO_FACTOR_FILTER_OPTIONS = [
  { value: 'unbound', label: '2FA 未绑定' },
  { value: 'pending', label: '2FA 待确认' },
  { value: 'bound', label: '2FA 已绑定' },
]

const SMS_FILTER_OPTIONS = [
  { value: 'true', label: '已接过码' },
  { value: 'false', label: '无接码记录' },
]

const QUALITY_FILTER_OPTIONS = [
  { value: 'unmarked', label: '未标记' },
  { value: 'normal', label: '正常' },
  { value: 'degraded', label: '降智' },
  { value: 'rate_limited', label: '限流' },
  { value: 'both', label: '降智 + 限流' },
]

const CLEANUP_FILTER_OPTIONS = [
  { value: 'deletable', label: '可删除（全部）' },
  { value: 'openai_deleted', label: 'OpenAI 已删除/停用' },
  { value: 'mailbox_locked', label: '邮箱失效且无 2FA' },
  { value: 'marked', label: '已标记 / 手动删除' },
  { value: 'recoverable', label: '暂不可删 / 可恢复' },
  { value: 'review', label: '待确认' },
  { value: 'unknown', label: '未判断' },
]

export const ACCOUNT_FILTER_FIELDS = [
  {
    key: 'filterStatus', label: '账号状态', placeholder: '全部状态', prefix: '状态：',
    options: STATUS_FILTER_OPTIONS, chatgptOnly: false,
  },
  {
    key: 'filterPlusStatus', label: '套餐 / Plus / Team', placeholder: '全部套餐', prefix: '套餐：',
    options: PLUS_TRIAL_FILTERS, chatgptOnly: true,
  },
  {
    key: 'filterTwoFactorStatus', label: '2FA 状态', placeholder: '全部', prefix: '',
    options: TWO_FACTOR_FILTER_OPTIONS, chatgptOnly: true,
  },
  {
    key: 'filterQualityStatus', label: '降智 / 限流', placeholder: '全部', prefix: '质量：',
    options: QUALITY_FILTER_OPTIONS, chatgptOnly: true,
  },
  {
    key: 'filterCleanupStatus', label: '能否删除', placeholder: '全部', prefix: '删除建议：',
    options: CLEANUP_FILTER_OPTIONS, chatgptOnly: true,
  },
  {
    key: 'filterSmsVerified', label: '接码记录', placeholder: '全部', prefix: '',
    options: SMS_FILTER_OPTIONS, chatgptOnly: false,
  },
] as const

export type AccountFilters = Record<(typeof ACCOUNT_FILTER_FIELDS)[number]['key'], string[]> & {
  createdAtStart: string
  createdAtEnd: string
}

export const EMPTY_ACCOUNT_FILTERS: AccountFilters = {
  filterStatus: [],
  filterPlusStatus: [],
  filterTwoFactorStatus: [],
  filterQualityStatus: [],
  filterCleanupStatus: [],
  filterSmsVerified: [],
  createdAtStart: '',
  createdAtEnd: '',
}

export type AccountFilterPresets = {
  items: { name: string; filters: AccountFilters }[]
  defaultName: string | null
}

export type AccountFilterState = {
  platform: string
  presets: AccountFilterPresets | null
  filters: AccountFilters
  activeName: string | null
}

export function hasInvalidFilterRange({ createdAtStart, createdAtEnd }: AccountFilters) {
  return Boolean(createdAtStart && createdAtEnd && Date.parse(createdAtStart) > Date.parse(createdAtEnd))
}

function isValidPreset(value: unknown, platform: string) {
  if (!value || typeof value !== 'object' || !('name' in value) || !('filters' in value)) return false
  if (typeof value.name !== 'string' || !value.name.trim()) return false
  const filters = value.filters as AccountFilters
  if (!filters || typeof filters !== 'object') return false

  for (const { key, options, chatgptOnly } of ACCOUNT_FILTER_FIELDS) {
    const values = filters[key]
    if (!Array.isArray(values) || !values.every((v) => options.some((option) => option.value === v))) return false
    if (chatgptOnly && platform !== 'chatgpt' && values.length) return false
  }
  const times = [filters.createdAtStart, filters.createdAtEnd]
  return times.every((time) => time === '' || (typeof time === 'string' && Number.isFinite(Date.parse(time))))
    && !hasInvalidFilterRange(filters)
}

const storageKey = (platform: string) => `account-filter-presets:v1:${platform}`

function readAccountFilterPresets(platform: string): AccountFilterPresets | null {
  try {
    const raw = localStorage.getItem(storageKey(platform))
    if (raw === null) return { items: [], defaultName: null }
    const { items, defaultName } = JSON.parse(raw)
    if (!Array.isArray(items) || !items.every((item) => isValidPreset(item, platform))) return null
    const names = new Set(items.map((item) => item.name))
    if (names.size !== items.length || (defaultName !== null && !names.has(defaultName))) return null
    return { items, defaultName }
  } catch {
    return null
  }
}

export function loadAccountFilterState(platform: string): AccountFilterState {
  const presets = readAccountFilterPresets(platform)
  const activeName = presets?.defaultName ?? null
  const filters = presets?.items.find((item) => item.name === activeName)?.filters ?? EMPTY_ACCOUNT_FILTERS
  return { platform, presets, filters, activeName }
}

export function writeAccountFilterPresets(platform: string, presets: AccountFilterPresets) {
  localStorage.setItem(storageKey(platform), JSON.stringify(presets))
}
