import { useState } from 'react'
import { Button, Checkbox, DatePicker, Input, Modal, Popconfirm, Popover, Select, Space, Tag, Typography, message } from 'antd'
import { BookOutlined, DeleteOutlined, DownOutlined, FilterOutlined, SaveOutlined, StarFilled, StarOutlined } from '@ant-design/icons'
import dayjs from 'dayjs'
import {
  ACCOUNT_FILTER_FIELDS,
  EMPTY_ACCOUNT_FILTERS,
  hasInvalidFilterRange,
  writeAccountFilterPresets,
  type AccountFilterPresets,
  type AccountFilters,
  type AccountFilterState,
} from '@/lib/accountFilters'

type AccountFilterBarProps = {
  state: AccountFilterState
  onChange: (next: AccountFilterState) => void
}

const formatFilterTime = (value: string) => (value ? dayjs(value).format('MM-DD HH:mm') : '不限')

export function AccountFilterBar({ state, onChange }: AccountFilterBarProps) {
  const { filters, platform, presets, activeName } = state
  const [panelOpen, setPanelOpen] = useState(false)
  const [presetsOpen, setPresetsOpen] = useState(false)
  const [saveName, setSaveName] = useState<string | null>(null)
  const [makeDefault, setMakeDefault] = useState(false)

  const fields = ACCOUNT_FILTER_FIELDS.filter((field) => !field.chatgptOnly || platform === 'chatgpt')
  const { createdAtStart, createdAtEnd } = filters
  const hasTime = Boolean(createdAtStart || createdAtEnd)
  const activeFields = fields.filter(({ key }) => filters[key].length > 0)
  const count = activeFields.length + Number(hasTime)
  const name = saveName?.trim() ?? ''
  const overwriting = presets?.items.some((item) => item.name === name)
  const canSave = presets !== null && count > 0 && !hasInvalidFilterRange(filters)

  function edit(patch: Partial<AccountFilters>) {
    onChange({ ...state, filters: { ...filters, ...patch }, activeName: null })
  }

  function clear() {
    onChange({ ...state, filters: EMPTY_ACCOUNT_FILTERS, activeName: null })
  }

  function persist(next: AccountFilterPresets, selectedName = activeName) {
    try {
      writeAccountFilterPresets(platform, next)
    } catch {
      message.error('筛选方案写入失败，请检查浏览器的本地存储权限和空间')
      return false
    }
    onChange({ ...state, presets: next, activeName: selectedName })
    return true
  }

  function save() {
    if (!presets || !canSave || !name) return
    const preset = { name, filters }
    const items = overwriting
      ? presets.items.map((item) => item.name === name ? preset : item)
      : [...presets.items, preset]
    const defaultName = makeDefault ? name : presets.defaultName
    if (persist({ items, defaultName }, name)) {
      setSaveName(null)
      message.success(overwriting ? '筛选方案已更新' : '筛选方案已保存')
    }
  }

  function remove(target: string) {
    if (!presets) return
    const items = presets.items.filter((item) => item.name !== target)
    const defaultName = presets.defaultName === target ? null : presets.defaultName
    if (persist({ items, defaultName }, activeName === target ? null : activeName)) {
      if (!items.length) setPresetsOpen(false)
      message.success('筛选方案已删除')
    }
  }

  return (
    <>
      <Popover
        trigger="click"
        placement="bottomLeft"
        open={panelOpen}
        onOpenChange={setPanelOpen}
        overlayClassName="accounts-filter-popover"
        content={(
          <div className="accounts-filter-panel">
            <div className="accounts-filter-grid">
              {fields.map(({ key, label, placeholder, options }) => (
                <label className="accounts-filter-field" key={key}>
                  <span>{label}</span>
                  <Select
                    mode="multiple"
                    allowClear
                    maxTagCount="responsive"
                    placeholder={placeholder}
                    value={filters[key]}
                    options={options}
                    onChange={(values) => edit({ [key]: values })}
                  />
                </label>
              ))}
              <label className="accounts-filter-field">
                <span>注册开始</span>
                <DatePicker
                  showTime
                  allowClear
                  placeholder="不限"
                  value={createdAtStart ? dayjs(createdAtStart) : null}
                  onChange={(value) => edit({ createdAtStart: value ? value.toISOString() : '' })}
                />
              </label>
              <label className="accounts-filter-field">
                <span>注册结束</span>
                <DatePicker
                  showTime
                  allowClear
                  placeholder="不限"
                  value={createdAtEnd ? dayjs(createdAtEnd) : null}
                  onChange={(value) => edit({ createdAtEnd: value ? value.toISOString() : '' })}
                />
              </label>
            </div>
            <div className="accounts-filter-footer">
              <Button type="text" size="small" disabled={!count} onClick={clear}>清空筛选</Button>
              <Space size={6}>
                <Button
                  size="small"
                  icon={<SaveOutlined />}
                  disabled={!canSave}
                  onClick={() => {
                    setPanelOpen(false)
                    setSaveName(activeName ?? '')
                    setMakeDefault(false)
                  }}
                >
                  保存为方案
                </Button>
                <Button size="small" type="primary" onClick={() => setPanelOpen(false)}>完成</Button>
              </Space>
            </div>
          </div>
        )}
      >
        <Button icon={<FilterOutlined />} type={count ? 'primary' : 'default'} ghost={count > 0}>
          筛选{count > 0 ? ` ${count}` : ''}
        </Button>
      </Popover>

      {presets === null && <Typography.Text type="danger">无法读取本地筛选方案</Typography.Text>}
      {presets && presets.items.length > 0 && (
        <Popover
          trigger="click"
          placement="bottomLeft"
          open={presetsOpen}
          onOpenChange={setPresetsOpen}
          content={(
            <div className="accounts-filter-presets">
              {presets.items.map((item) => {
                const isDefault = item.name === presets.defaultName
                const defaultAction = isDefault ? '取消默认' : '设为默认'
                return (
                  <div key={item.name} className="accounts-filter-preset-row">
                    <Button
                      type="text"
                      className="accounts-filter-preset-apply"
                      title={item.name}
                      aria-pressed={item.name === activeName}
                      onClick={() => {
                        onChange({ ...state, filters: { ...item.filters }, activeName: item.name })
                        setPresetsOpen(false)
                      }}
                    >
                      <span className="accounts-filter-preset-name">{item.name}</span>
                    </Button>
                    <Button
                      type="text"
                      size="small"
                      icon={isDefault ? <StarFilled /> : <StarOutlined />}
                      title={defaultAction}
                      aria-label={`${item.name}，${defaultAction}`}
                      aria-pressed={isDefault}
                      onClick={() => persist({ ...presets, defaultName: isDefault ? null : item.name })}
                    />
                    <Popconfirm
                      title={`删除筛选方案「${item.name}」？`}
                      okText="删除"
                      okButtonProps={{ danger: true }}
                      cancelText="取消"
                      onConfirm={() => remove(item.name)}
                    >
                      <Button type="text" size="small" icon={<DeleteOutlined />} title="删除方案" aria-label={`删除方案 ${item.name}`} />
                    </Popconfirm>
                  </div>
                )
              })}
            </div>
          )}
        >
          <Button icon={<BookOutlined />} title={activeName ?? '筛选方案'}>
            <span className="accounts-filter-preset-name">{activeName ?? '筛选方案'}</span>
            <DownOutlined />
          </Button>
        </Popover>
      )}

      {activeFields.map(({ key, prefix, options }) => (
        <Tag key={key} closable className="accounts-filter-chip" onClose={() => edit({ [key]: [] })}>
          {prefix}{filters[key].map((value) => options.find((option) => option.value === value)?.label).join('、')}
        </Tag>
      ))}
      {hasTime && (
        <Tag closable className="accounts-filter-chip" onClose={() => edit({ createdAtStart: '', createdAtEnd: '' })}>
          注册：{formatFilterTime(createdAtStart)} ~ {formatFilterTime(createdAtEnd)}
        </Tag>
      )}
      {count > 0 && (
        <Button type="link" size="small" className="accounts-filter-clear" onClick={clear}>清空</Button>
      )}

      <Modal
        title="保存筛选方案"
        open={saveName !== null}
        width={360}
        okText={overwriting ? '覆盖保存' : '保存'}
        okButtonProps={{ disabled: !name || !canSave }}
        cancelText="取消"
        onOk={save}
        onCancel={() => setSaveName(null)}
        destroyOnHidden
      >
        <Space direction="vertical" style={{ width: '100%' }}>
          <Input
            autoFocus
            aria-label="方案名称"
            placeholder="方案名称"
            value={saveName ?? ''}
            maxLength={40}
            onChange={(event) => setSaveName(event.target.value)}
            onPressEnter={(event) => {
              if (!event.nativeEvent.isComposing && !overwriting) save()
            }}
          />
          {overwriting && <Typography.Text type="warning">点击「覆盖保存」将替换同名方案的筛选条件</Typography.Text>}
          <Checkbox
            checked={makeDefault || name === presets?.defaultName}
            disabled={name === presets?.defaultName}
            onChange={(event) => setMakeDefault(event.target.checked)}
          >
            设为默认，下次打开自动应用
          </Checkbox>
          <Typography.Text type="secondary">仅在当前浏览器保存面板条件，邮箱搜索单独生效。</Typography.Text>
        </Space>
      </Modal>
    </>
  )
}
