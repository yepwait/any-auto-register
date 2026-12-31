import { Alert, Space, Switch, Tag } from 'antd'

type ChatGPTBind2faSwitchProps = {
  enabled: boolean
  onChange: (enabled: boolean) => void
}

export function ChatGPTBind2faSwitch({
  enabled,
  onChange,
}: ChatGPTBind2faSwitchProps) {
  return (
    <Alert
      type={enabled ? 'success' : 'info'}
      showIcon
      message={
        <Space align="center" wrap>
          <span>新注册账号自动绑定 2FA</span>
          <Tag color={enabled ? 'processing' : 'default'}>
            {enabled ? '已开启' : '当前关闭'}
          </Tag>
        </Space>
      }
      description={
        enabled
          ? '注册成功后自动启用 TOTP 双因素，密钥会写入账号详情并显示在任务日志中。密钥只下发一次，请及时备份。'
          : '打开右侧开关后，创建的新账号会自动绑定 TOTP 双因素；现有账号不受影响。'
      }
      action={
        <Switch
          checked={enabled}
          checkedChildren="自动绑定"
          unCheckedChildren="关闭"
          onChange={onChange}
        />
      }
    />
  )
}
