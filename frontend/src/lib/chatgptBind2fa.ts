export const CHATGPT_BIND_2FA_STORAGE_KEY = 'chatgpt-bind-2fa'

// 默认开：新号绑定 TOTP 后，密码登录仍可恢复；密钥会随账号落库。
export const DEFAULT_CHATGPT_BIND_2FA = true

export function loadChatGPTBind2fa(): boolean {
  if (typeof window === 'undefined') return DEFAULT_CHATGPT_BIND_2FA
  const stored = window.localStorage.getItem(CHATGPT_BIND_2FA_STORAGE_KEY)
  if (stored === null) return DEFAULT_CHATGPT_BIND_2FA
  return stored === '1'
}

export function saveChatGPTBind2fa(enabled: boolean): void {
  if (typeof window === 'undefined') return
  window.localStorage.setItem(CHATGPT_BIND_2FA_STORAGE_KEY, enabled ? '1' : '0')
}
