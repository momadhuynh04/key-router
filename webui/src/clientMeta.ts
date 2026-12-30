export type ClientKey = 'claude' | 'codex'
export type IdeKey = 'vscode' | 'vscodium' | 'cursor'
export type AnyClientKey = ClientKey | IdeKey

export const CLIENT_KEYS: ClientKey[] = ['claude', 'codex']
export const IDE_KEYS: IdeKey[] = ['vscode', 'vscodium', 'cursor']
export const ALL_CLIENT_KEYS: AnyClientKey[] = [...CLIENT_KEYS, ...IDE_KEYS]

export type ClientState = {
  installed: boolean
  configured: boolean
  config_path: string
}

export type IntegrationState = {
  default_model: string
  selected: string[]
  claude: ClientState
  codex: ClientState
  ides?: Record<IdeKey, ClientState>
}

export const CLIENT_META: Record<AnyClientKey, { label: string; hint: string; icon: string }> = {
  claude: {
    label: 'Claude Code',
    hint: 'env + modelPicker',
    icon: '/clients/claude.png',
  },
  codex: {
    label: 'Codex',
    hint: 'provider + model catalog',
    icon: '/clients/codex.png',
  },
  vscode: {
    label: 'VS Code',
    hint: 'Claude extension · disable sign-in prompt',
    icon: '/clients/vscode.png',
  },
  vscodium: {
    label: 'VSCodium',
    hint: 'Claude extension · disable sign-in prompt',
    icon: '/clients/vscodium.png',
  },
  cursor: {
    label: 'Cursor',
    hint: 'Claude extension · disable sign-in prompt',
    icon: '/clients/cursor.png',
  },
}

export function getClientState(state: IntegrationState, key: AnyClientKey): ClientState {
  if (key === 'claude' || key === 'codex') return state[key]
  return state.ides?.[key] || { installed: false, configured: false, config_path: '' }
}
