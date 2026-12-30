export type ThemeId = 'default' | 'night' | 'pink'

export const THEME_STORAGE_KEY = 'key-router-theme'

export const THEME_OPTIONS: {
  id: ThemeId
  name: string
  description: string
  swatches: string[]
}[] = [
  {
    id: 'default',
    name: 'Default',
    description: 'Graphite surfaces with a sky accent.',
    swatches: ['#0a0a0b', '#1a1a1d', '#38bdf8'],
  },
  {
    id: 'night',
    name: 'Night blue',
    description: 'Deep navy surfaces with a cool blue accent.',
    swatches: ['#050a14', '#101a2e', '#60a5fa'],
  },
  {
    id: 'pink',
    name: 'Soft pink',
    description: 'Blush surfaces with a soft rose accent.',
    swatches: ['#fff8fb', '#ffe8f0', '#db2777'],
  },
]

function isThemeId(value: string | null): value is ThemeId {
  return value === 'default' || value === 'night' || value === 'pink'
}

export function getStoredTheme(): ThemeId {
  try {
    const stored = window.localStorage.getItem(THEME_STORAGE_KEY)
    return isThemeId(stored) ? stored : 'default'
  } catch {
    return 'default'
  }
}

export function applyTheme(theme: ThemeId) {
  if (theme === 'default') {
    delete document.documentElement.dataset.theme
  } else {
    document.documentElement.dataset.theme = theme
  }
  try {
    window.localStorage.setItem(THEME_STORAGE_KEY, theme)
  } catch {
    // localStorage can be unavailable in private browsing; theme still applies for this tab
  }
}

export function initTheme() {
  const theme = getStoredTheme()
  if (theme === 'default') {
    delete document.documentElement.dataset.theme
  } else {
    document.documentElement.dataset.theme = theme
  }
}
