import { useEffect, useState } from 'react'
import { THEME_OPTIONS, applyTheme, getStoredTheme, type ThemeId } from './theme'


type KeyRow = {
  scope: 'builtin' | 'custom'
  id: string
  label: string
  has_key: boolean
  preview: string
  source: 'json' | 'missing'
}

type BaseUrlRow = {
  id: string
  label: string
  value: string
  default: string
  source: 'json' | 'default'
}

type RuntimeSettings = {
  stream_mode: 'retry' | 'stream'
  rate_limit_rpm: number
  rate_limit_max_wait_sec: number
  codex_context_window: number
}

type NotificationSound = {
  id: string
  name: string
  builtin: boolean
}

type NotificationSettings = {
  enabled: boolean
  sound: string
  sounds: NotificationSound[]
}

type RouteLimit = { enable?: boolean; max_images?: number; keep_recent?: number; placeholder?: boolean; max_bytes?: number }

type ImageLimits = {
  enable: boolean
  max_images: number
  keep_recent: number
  placeholder: boolean
  max_bytes: number
  routes: Record<string, RouteLimit>
}

type SettingsData = {
  keys: KeyRow[]
  base_urls: BaseUrlRow[]
  runtime: RuntimeSettings
  notifications: NotificationSettings
  image_limits: ImageLimits
  allowed_roots: string[]
  secrets_path: string
}

const inputCls = "w-full h-9 rounded-lg bg-surface-900 border border-border px-3 text-sm text-text-primary placeholder:text-text-muted focus:outline-none focus:ring-2 focus:ring-brand/30 focus:border-brand"
const labelCls = "block text-[11px] font-medium tracking-widest uppercase text-text-muted mb-1.5"

const SOURCE_TEXT: Record<KeyRow['source'], string> = {
  json: 'Stored in secrets.json',
  missing: 'Missing',
}

function SourcePill({ source }: { source: KeyRow['source'] }) {
  const cls = source === 'json'
    ? 'border-success/30 bg-success/10 text-success'
    : 'border-danger/30 bg-danger/10 text-danger'
  return (
    <span className={`inline-flex items-center gap-1.5 rounded-full border px-2 py-0.5 text-[10px] font-medium uppercase tracking-wider ${cls}`}>
      <span className={`h-1.5 w-1.5 rounded-full ${source === 'json' ? 'bg-success' : 'bg-danger'}`} />
      {SOURCE_TEXT[source]}
    </span>
  )
}

function endpointHint(id: string): string {
  switch (id) {
    case 'openrouter': return 'OpenAI: <base>/v1/chat/completions · Anthropic: <base>/v1/messages'
    case 'deepseek_anthropic': return '<base>/v1/messages'
    case 'deepseek_openai': return '<base>/chat/completions'
    case 'google': return '<base>/models/{model}:generateContent'
    case 'commandcode': return '<base>/chat/completions'
    default: return ''
  }
}

export default function SettingsPanel({ onOpenProviders, onKeysChanged }: {
  onOpenProviders: () => void
  onKeysChanged: () => void
}) {
  const [data, setData] = useState<SettingsData | null>(null)
  const [keyDrafts, setKeyDrafts] = useState<Record<string, string>>({})
  const [baseDrafts, setBaseDrafts] = useState<Record<string, string>>({})
  const [runtimeDraft, setRuntimeDraft] = useState<RuntimeSettings | null>(null)
  const [imageDraft, setImageDraft] = useState<ImageLimits | null>(null)
  const [rootsDraft, setRootsDraft] = useState<string[] | null>(null)
  const [lastRpm, setLastRpm] = useState(40)
  const [rpmText, setRpmText] = useState<string | null>(null)
  const [busy, setBusy] = useState<string | null>(null)
  const [error, setError] = useState("")
  const [notice, setNotice] = useState("")
  const [theme, setTheme] = useState<ThemeId>(() => getStoredTheme())

  useEffect(() => {
    fetch('/api/settings').then(r => r.json()).then(setData).catch(() => setError('Could not load settings.'))
  }, [])

  const selectTheme = (id: ThemeId) => {
    applyTheme(id)
    setTheme(id)
  }

  const mutate = async (path: string, method: string, body: unknown, success: string) => {
    setBusy(`${method}:${path}`)
    setError("")
    setNotice("")
    try {
      const res = await fetch(path, {
        method,
        headers: body === undefined ? undefined : { 'Content-Type': 'application/json' },
        body: body === undefined ? undefined : JSON.stringify(body),
      })
      const payload = await res.json().catch(() => ({}))
      if (!res.ok) {
        const msg = typeof payload.detail === 'string' ? payload.detail : payload.detail ? JSON.stringify(payload.detail) : `Request failed (${res.status})`
        throw new Error(msg)
      }
      setData(payload as SettingsData)
      setNotice(success)
      onKeysChanged()
      return true
    } catch (e: any) {
      setError(e.message || String(e))
      return false
    } finally {
      setBusy(null)
    }
  }

  const saveKey = async (key: KeyRow) => {
    const draftKey = `${key.scope}:${key.id}`
    const value = (keyDrafts[draftKey] || '').trim()
    if (!value) return
    const ok = await mutate(`/api/settings/keys/${key.scope}/${encodeURIComponent(key.id)}`, 'PUT', { value }, 'Key saved. Applied immediately — no restart needed.')
    if (ok) setKeyDrafts(drafts => ({ ...drafts, [draftKey]: '' }))
  }

  const removeKey = async (key: KeyRow) => {
    if (!confirm(`Remove the ${key.scope === 'builtin' ? 'built-in' : 'custom'} key for "${key.label}"?`)) return
    const draftKey = `${key.scope}:${key.id}`
    const ok = await mutate(`/api/settings/keys/${key.scope}/${encodeURIComponent(key.id)}`, 'DELETE', undefined, 'Key removed.')
    if (ok) setKeyDrafts(drafts => ({ ...drafts, [draftKey]: '' }))
  }

  const saveBaseUrl = async (row: BaseUrlRow) => {
    const value = (baseDrafts[row.id] ?? row.value).trim()
    if (!value) return
    const ok = await mutate(`/api/settings/base-urls/${encodeURIComponent(row.id)}`, 'PUT', { value }, 'Base URL saved. Applied immediately — no restart needed.')
    if (ok) setBaseDrafts(drafts => ({ ...drafts, [row.id]: '' }))
  }

  const resetBaseUrl = async (row: BaseUrlRow) => {
    if (!confirm(`Reset the ${row.label} base URL to the default?`)) return
    await mutate(`/api/settings/base-urls/${encodeURIComponent(row.id)}`, 'DELETE', undefined, 'Base URL reset to default.')
  }

  const runtime = runtimeDraft ?? data?.runtime

  const patchRuntime = (patch: Partial<RuntimeSettings>) => {
    if (!data) return
    setRuntimeDraft({ ...(runtimeDraft ?? data.runtime), ...patch })
  }

  const saveRuntime = async () => {
    if (!data) return
    const value = runtimeDraft ?? data.runtime
    const ok = await mutate('/api/settings/runtime', 'PUT', value, 'Runtime settings saved. Applied on the next request.')
    if (ok) {
      setRuntimeDraft(null)
      setRpmText(null)
    }
  }

  const imageLimits = imageDraft ?? data?.image_limits

  const patchImageLimits = (patch: Partial<ImageLimits>) => {
    if (!data) return
    setImageDraft({ ...(imageDraft ?? data.image_limits), ...patch })
  }

  const patchRouteLimit = (route: string, patch: RouteLimit) => {
    if (!imageLimits) return
    const current = imageLimits.routes?.[route] ?? {}
    patchImageLimits({ routes: { ...imageLimits.routes, [route]: { ...current, ...patch } } })
  }

  const saveNotifications = async (patch: Partial<{ enabled: boolean; sound: string }>) => {
    if (!data) return
    const current = data.notifications
    const next = { enabled: current.enabled, sound: current.sound, ...patch }
    await mutate('/api/settings/notifications', 'PUT', next, 'Notification settings saved.')
  }

  const uploadNotificationSound = async (file: File) => {
    try {
      const dataUrl = await new Promise<string>((resolve, reject) => {
        const reader = new FileReader()
        reader.onload = () => resolve(String(reader.result || ''))
        reader.onerror = () => reject(reader.error)
        reader.readAsDataURL(file)
      })
      const base64 = dataUrl.includes(',') ? dataUrl.split(',', 2)[1] : dataUrl
      await mutate(
        '/api/settings/notifications/sound',
        'POST',
        { filename: file.name, data_base64: base64 },
        'Sound uploaded and selected.',
      )
    } catch (e: any) {
      setError(e?.message || String(e))
    }
  }

  const testNotificationSound = async () => {
    if (!data) return
    setError("")
    try {
      const res = await fetch('/api/settings/notifications/test', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ sound: data.notifications.sound }),
      })
      if (!res.ok) throw new Error(`Test failed (${res.status})`)
      setNotice('Playing test sound.')
    } catch (e: any) {
      setError(e.message || String(e))
    }
  }

  const deleteNotificationSound = async () => {
    if (!data) return
    const sound = data.notifications.sound
    if (!sound || sound === 'default') return
    if (!confirm(`Remove custom sound "${sound}"?`)) return
    await mutate(
      `/api/settings/notifications/sound/${encodeURIComponent(sound)}`,
      'DELETE',
      undefined,
      'Custom sound removed.',
    )
  }

  const saveImageLimits = async () => {
    if (!data) return
    const value = imageDraft ?? data.image_limits
    const ok = await mutate('/api/settings/image-limits', 'PUT', value, 'Image limits saved. Applied on the next request.')
    if (ok) setImageDraft(null)
  }

  const saveAllowedRoots = async () => {
    if (!data) return
    const value = (rootsDraft ?? data.allowed_roots ?? []).map(root => root.trim()).filter(Boolean)
    const ok = await mutate('/api/settings/allowed-roots', 'PUT', { allowed_roots: value }, 'Allowed roots saved. Applied immediately.')
    if (ok) setRootsDraft(null)
  }

  const browseAllowedRoot = async (index: number) => {
    if (!data) return
    const current = rootsDraft ?? data.allowed_roots ?? []
    try {
      const res = await fetch('/api/browse-folder')
      const payload = await res.json()
      if (payload.path) {
        const next = [...current]
        next[index] = payload.path
        setRootsDraft(next)
      }
    } catch (e: any) {
      setError(e?.message || String(e))
    }
  }

  const setRpm = (value: number) => {
    if (value > 0) setLastRpm(value)
    patchRuntime({ rate_limit_rpm: value })
  }

  const handleRpmChange = (text: string) => {
    setRpmText(text)
    const value = Math.floor(Number(text))
    if (Number.isFinite(value) && value > 0) {
      setRpm(Math.min(100000, value))
    }
  }

  const handleRpmBlur = () => {
    const value = Math.floor(Number(rpmText ?? ''))
    if (!Number.isFinite(value) || value <= 0) {
      setRpm(0)
    }
    setRpmText(null)
  }

  const toggleUnlimited = () => {
    if (!data) return
    const current = (runtimeDraft ?? data.runtime).rate_limit_rpm
    setRpmText(null)
    if (current > 0) {
      setLastRpm(current)
      setRpm(0)
    } else {
      setRpm(lastRpm > 0 ? lastRpm : 40)
    }
  }

  if (!data) {
    return (
      <div className="border-b border-border py-6 text-sm text-text-muted">
        {error || 'Loading settings…'}
      </div>
    )
  }

  const builtinKeys = data.keys.filter(k => k.scope === 'builtin')
  const customKeys = data.keys.filter(k => k.scope === 'custom')

  const renderKeyRow = (key: KeyRow) => {
    const draftKey = `${key.scope}:${key.id}`
    const draft = keyDrafts[draftKey] || ''
    const rowBusy = busy !== null
    return (
      <div key={draftKey} className="grid gap-3 border-y border-border py-3 lg:grid-cols-[minmax(0,1fr)_minmax(0,1.2fr)_auto] lg:items-end">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-sm font-medium text-text-primary">{key.label}</span>
            <code className="text-[11px] text-text-muted">{key.id}</code>
            <SourcePill source={key.source} />
          </div>
          <p className="mt-1 font-mono text-xs text-text-muted">{key.has_key ? key.preview : 'no key configured'}</p>
        </div>
        <input
          type="password"
          value={draft}
          onChange={e => setKeyDrafts(drafts => ({ ...drafts, [draftKey]: e.target.value }))}
          placeholder={key.has_key ? 'Replace key…' : 'Paste API key…'}
          autoComplete="off"
          className={inputCls}
        />
        <div className="flex items-center gap-2">
          <button onClick={() => saveKey(key)} disabled={!draft.trim() || rowBusy} className="h-9 rounded-full bg-brand px-4 text-xs font-medium text-white transition-colors hover:bg-brand-muted disabled:cursor-not-allowed disabled:opacity-40">Save</button>
          <button
            onClick={() => removeKey(key)}
            disabled={key.source !== 'json' || rowBusy}
            className="h-9 rounded-full border border-border bg-surface-900 px-4 text-xs font-medium text-text-muted transition-colors hover:text-danger disabled:cursor-not-allowed disabled:opacity-40"
          >Remove</button>
        </div>
      </div>
    )
  }

  return (
    <div className="space-y-6">
      <div className="border-b border-border pb-6">
        <div className="mb-4">
          <h2 className="text-[13px] font-semibold tracking-widest uppercase text-text-secondary">Appearance</h2>
          <p className="mt-1.5 max-w-2xl text-sm leading-relaxed text-text-secondary">
            Dashboard color theme. Saved in this browser and applied immediately.
          </p>
        </div>
        <div className="grid gap-3 sm:grid-cols-3">
          {THEME_OPTIONS.map(option => {
            const active = theme === option.id
            return (
              <button
                key={option.id}
                type="button"
                onClick={() => selectTheme(option.id)}
                aria-pressed={active}
                className={`flex items-center justify-between gap-3 border-b-2 pb-3 pt-1 text-left transition-colors ${
                  active ? 'border-brand' : 'border-border hover:border-text-muted'
                }`}
              >
                <span className="min-w-0">
                  <span className={`block text-sm font-medium ${active ? 'text-brand' : 'text-text-primary'}`}>{option.name}</span>
                  <span className="mt-0.5 block text-xs leading-relaxed text-text-muted">{option.description}</span>
                </span>
                <span className="flex shrink-0 items-center gap-1">
                  {option.swatches.map(color => (
                    <span
                      key={color}
                      className="h-4 w-4 rounded-full border border-border"
                      style={{ backgroundColor: color }}
                    />
                  ))}
                </span>
              </button>
            )
          })}
        </div>
      </div>

      <div className="border-b border-border pb-6">
        <div className="mb-4">
          <h2 className="text-[13px] font-semibold tracking-widest uppercase text-text-secondary">Provider API keys</h2>
          <p className="mt-1.5 max-w-2xl text-sm leading-relaxed text-text-secondary">
            Keys are stored in <code className="rounded border border-border bg-surface-850 px-1.5 py-0.5 font-mono text-xs">{data.secrets_path}</code> and
            applied on the next request — no restart. The dashboard only ever receives a masked preview.
          </p>
        </div>
        <div className="space-y-2">
          {builtinKeys.map(renderKeyRow)}
        </div>
      </div>

      <div className="border-b border-border pb-6">
        <div className="mb-4 flex flex-wrap items-start justify-between gap-3">
          <div>
            <h2 className="text-[13px] font-semibold tracking-widest uppercase text-text-secondary">Custom provider keys</h2>
            <p className="mt-1.5 max-w-2xl text-sm leading-relaxed text-text-secondary">
              One key per custom provider, stored the same way. Edit a provider to change its endpoint or models.
            </p>
          </div>
          <button onClick={onOpenProviders} className="text-xs text-text-muted transition-colors hover:text-brand">Manage providers →</button>
        </div>
        {customKeys.length === 0 ? (
          <div className="border-y border-dashed border-border py-8 text-center text-sm text-text-muted">
            No custom providers yet. Add one on the Providers tab.
          </div>
        ) : (
          <div className="space-y-2">
            {customKeys.map(renderKeyRow)}
          </div>
        )}
      </div>

      <div className="border-b border-border pb-6">
        <h2 className="text-[13px] font-semibold tracking-widest uppercase text-text-secondary">Base URLs</h2>
        <p className="mt-1.5 mb-4 max-w-2xl text-sm leading-relaxed text-text-secondary">
          Upstream API roots for the built-in providers. Leave a row untouched to keep the default/environment value.
        </p>
        <div className="space-y-3">
          {data.base_urls.map(row => {
            const draft = baseDrafts[row.id] ?? row.value
            const rowBusy = busy !== null
            const changed = draft.trim() !== row.value
            return (
              <div key={row.id} className="border-y border-border py-3">
                <div className="grid gap-3 lg:grid-cols-[minmax(0,1fr)_minmax(0,1.6fr)_auto] lg:items-end">
                  <div className="min-w-0">
                    <label className={labelCls}>{row.label}</label>
                    <p className="font-mono text-[11px] text-text-muted break-all">{endpointHint(row.id)}</p>
                  </div>
                  <input
                    value={draft}
                    onChange={e => setBaseDrafts(drafts => ({ ...drafts, [row.id]: e.target.value }))}
                    className={inputCls}
                  />
                  <div className="flex items-center gap-2">
                    <button onClick={() => saveBaseUrl(row)} disabled={!draft.trim() || !changed || rowBusy} className="h-9 rounded-full bg-brand px-4 text-xs font-medium text-white transition-colors hover:bg-brand-muted disabled:cursor-not-allowed disabled:opacity-40">Save</button>
                    <button onClick={() => resetBaseUrl(row)} disabled={row.source === 'default' || rowBusy} className="h-9 rounded-full border border-border bg-surface-900 px-4 text-xs font-medium text-text-muted transition-colors hover:text-danger disabled:cursor-not-allowed disabled:opacity-40">Reset</button>
                  </div>
                </div>
                <p className="mt-2 text-[11px] text-text-muted">
                  {row.source === 'json' ? 'Overridden in secrets.json' : `Default: ${row.default}`}
                </p>
              </div>
            )
          })}
        </div>
      </div>

      <div className="border-b border-border pb-6">
        <div className="mb-4">
          <h2 className="text-[13px] font-semibold tracking-widest uppercase text-text-secondary">Runtime</h2>
          <p className="mt-1.5 max-w-2xl text-sm leading-relaxed text-text-secondary">
            Streaming strategy and upstream request pacing. Saved values apply on the next request — no restart.
          </p>
        </div>

        <div className="space-y-4 border-y border-border py-3">
          <div>
            <label className={labelCls}>Stream mode</label>
            <div className="flex flex-wrap gap-2">
              {([
                { id: 'retry' as const, label: 'Buffered + retry' },
                { id: 'stream' as const, label: 'Stream through (no retry)' },
              ]).map(opt => {
                const active = (runtime ?? data.runtime).stream_mode === opt.id
                return (
                  <button
                    key={opt.id}
                    onClick={() => patchRuntime({ stream_mode: opt.id })}
                    className={`h-9 rounded-full border px-4 text-xs font-medium transition-colors ${
                      active
                        ? 'border-brand bg-brand/10 text-brand'
                        : 'border-border bg-surface-900 text-text-muted hover:text-text-primary'
                    }`}
                  >
                    {opt.label}
                  </button>
                )
              })}
            </div>
            <p className="mt-1.5 text-[11px] leading-relaxed text-text-muted">
              <strong className="font-medium text-text-secondary">Buffered + retry</strong> waits for the whole reply so a model that stops mid-task can be retried (in-process web search needs this).
              <strong className="ml-1 font-medium text-text-secondary">Stream through</strong> shows the first token immediately but cannot retry and skips in-process web search.
            </p>
          </div>

          <div className="grid gap-3 lg:grid-cols-2">
            <div>
              <div className="mb-1.5 flex items-center justify-between gap-2">
                <span className="text-[11px] font-medium tracking-widest uppercase text-text-muted">Requests per minute</span>
                <label className="inline-flex cursor-pointer items-center gap-1.5 text-[11px] font-medium text-text-muted">
                  <input
                    type="checkbox"
                    checked={(runtime ?? data.runtime).rate_limit_rpm <= 0}
                    onChange={toggleUnlimited}
                    className="h-3.5 w-3.5 accent-brand"
                  />
                  Unlimited
                </label>
              </div>
              <input
                type="number"
                min={1}
                max={100000}
                disabled={(runtime ?? data.runtime).rate_limit_rpm <= 0}
                value={rpmText ?? ((runtime ?? data.runtime).rate_limit_rpm > 0 ? String((runtime ?? data.runtime).rate_limit_rpm) : '')}
                placeholder="Unlimited"
                onChange={e => handleRpmChange(e.target.value)}
                onBlur={handleRpmBlur}
                className={`${inputCls} disabled:cursor-not-allowed disabled:opacity-50`}
              />
            </div>
            <div>
              <label className={labelCls}>Max queue wait (s)</label>
              <input
                type="number"
                min={0}
                max={3600}
                value={(runtime ?? data.runtime).rate_limit_max_wait_sec}
                onChange={e => patchRuntime({ rate_limit_max_wait_sec: Number(e.target.value) || 0 })}
                className={inputCls}
              />
            </div>
          </div>
          <p className="text-[11px] leading-relaxed text-text-muted">
            <strong className="font-medium text-text-secondary">Unlimited</strong> turns the cap off. Otherwise upstream calls over the limit wait for the 60-second window to free a slot, then are released; a request waiting longer than the max wait fails with 429.
          </p>

          <div>
            <label className={labelCls}>Codex context window (tokens)</label>
            <input
              type="number"
              min={0}
              max={10000000}
              step={1000}
              value={(runtime ?? data.runtime).codex_context_window ?? 0}
              onChange={e => patchRuntime({ codex_context_window: Number(e.target.value) || 0 })}
              className={inputCls}
              placeholder="0 = leave to Codex"
            />
            <p className="mt-1.5 text-[11px] leading-relaxed text-text-muted">
              Written to <code className="font-mono">~/.codex/config.toml</code> as <code className="font-mono">model_context_window</code> when Codex is set up or this setting is saved. Codex uses it to decide when to compact; 0 leaves Codex's own value alone.
            </p>
          </div>

          <div className="flex justify-end">
            <button
              onClick={saveRuntime}
              disabled={busy !== null || !runtimeDraft}
              className="h-9 rounded-full bg-brand px-4 text-xs font-medium text-white transition-colors hover:bg-brand-muted disabled:cursor-not-allowed disabled:opacity-40"
            >
              Save
            </button>
          </div>
        </div>
      </div>

      <div className="border-b border-border pb-6">
        <div className="mb-4">
          <h2 className="text-[13px] font-semibold tracking-widest uppercase text-text-secondary">Allowed roots</h2>
          <p className="mt-1.5 max-w-2xl text-sm leading-relaxed text-text-secondary">
            Workspace safety fence shared by project-level Skills, the Test lab and personal tools. Project and
            workdir paths must resolve inside one of these folders (symlinks are followed).
          </p>
        </div>
        <div className="space-y-3 border-y border-border py-3">
          {(rootsDraft ?? data.allowed_roots ?? []).length === 0 && (
            <p className="text-xs text-text-muted">No allowed roots yet — add at least one folder to enable project skills and Test lab runs.</p>
          )}
          {(rootsDraft ?? data.allowed_roots ?? []).map((root, index) => (
            <div key={index} className="flex flex-wrap items-center gap-2">
              <input
                value={root}
                onChange={e => {
                  const current = [...(rootsDraft ?? data.allowed_roots ?? [])]
                  current[index] = e.target.value
                  setRootsDraft(current)
                }}
                placeholder="/absolute/path/to/projects"
                className={`${inputCls} min-w-[240px] flex-1`}
              />
              <button
                type="button"
                onClick={() => browseAllowedRoot(index)}
                className="h-9 rounded-full border border-border bg-surface-900 px-4 text-xs font-medium text-text-secondary transition-colors hover:bg-surface-800"
              >
                Browse…
              </button>
              <button
                type="button"
                onClick={() => {
                  const current = [...(rootsDraft ?? data.allowed_roots ?? [])]
                  current.splice(index, 1)
                  setRootsDraft(current)
                }}
                className="h-9 rounded-full border border-border bg-surface-900 px-4 text-xs font-medium text-text-muted transition-colors hover:text-danger"
              >
                Remove
              </button>
            </div>
          ))}
          <div className="flex flex-wrap items-center justify-between gap-3">
            <button
              type="button"
              onClick={() => setRootsDraft([...(rootsDraft ?? data.allowed_roots ?? []), ''])}
              className="h-9 rounded-full border border-border bg-surface-900 px-4 text-xs font-medium text-text-secondary transition-colors hover:bg-surface-800"
            >
              + Add root
            </button>
            <button
              onClick={saveAllowedRoots}
              disabled={busy !== null}
              className="h-9 rounded-full bg-brand px-4 text-xs font-medium text-white transition-colors hover:bg-brand-muted disabled:cursor-not-allowed disabled:opacity-40"
            >
              Save
            </button>
          </div>
        </div>
      </div>

      <div className="border-b border-border pb-6">
        <div className="mb-4">
          <h2 className="text-[13px] font-semibold tracking-widest uppercase text-text-secondary">Notifications</h2>
          <p className="mt-1.5 max-w-2xl text-sm leading-relaxed text-text-secondary">
            Play a loud chime when a Codex or Claude Code turn finishes with a final reply (no tool call).
            Custom sounds live in <code className="rounded border border-border bg-surface-850 px-1.5 py-0.5 font-mono text-xs">.key-router/notifications/</code>.
          </p>
        </div>
        <div className="space-y-4 border-y border-border py-3">
          <label className="flex cursor-pointer items-start justify-between gap-4">
            <span>
              <span className="text-sm text-text-primary">Sound notification when an agent finishes</span>
              <span className="mt-0.5 block text-[11px] leading-relaxed text-text-muted">
                Triggers only when the response has no tool call, so shell/tool loops do not beep. Enabled by default; the default chime is loud.
              </span>
            </span>
            <input
              type="checkbox"
              checked={data.notifications.enabled}
              onChange={e => saveNotifications({ enabled: e.target.checked })}
              disabled={busy !== null}
              className="mt-0.5 h-4 w-4 shrink-0 accent-brand"
            />
          </label>

          <div className="grid gap-3 lg:grid-cols-[minmax(0,1fr)_auto] lg:items-end">
            <div>
              <label className={labelCls}>Sound</label>
              <select
                value={data.notifications.sound}
                onChange={e => saveNotifications({ sound: e.target.value })}
                disabled={busy !== null}
                className={inputCls}
              >
                {data.notifications.sounds.map(s => (
                  <option key={s.id} value={s.id}>
                    {s.name}{s.builtin ? ' (default)' : ''}
                  </option>
                ))}
              </select>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <button
                onClick={testNotificationSound}
                disabled={busy !== null}
                className="h-9 rounded-full border border-border bg-surface-900 px-4 text-xs font-medium text-text-secondary transition-colors hover:text-brand disabled:opacity-40"
              >Play test</button>
              <label className={`inline-flex h-9 cursor-pointer items-center rounded-full bg-brand px-4 text-xs font-medium text-white transition-colors hover:bg-brand-muted ${busy !== null ? 'pointer-events-none opacity-40' : ''}`}>
                Upload sound
                <input
                  type="file"
                  accept=".wav,.mp3,.ogg,.flac,audio/*"
                  className="hidden"
                  onChange={e => {
                    const file = e.target.files?.[0]
                    if (file) uploadNotificationSound(file)
                    e.target.value = ''
                  }}
                />
              </label>
              {data.notifications.sound !== 'default' && (
                <button
                  onClick={deleteNotificationSound}
                  disabled={busy !== null}
                  className="h-9 rounded-full border border-border bg-surface-900 px-4 text-xs font-medium text-text-muted transition-colors hover:text-danger disabled:opacity-40"
                >Delete</button>
              )}
            </div>
          </div>
          <p className="text-[11px] leading-relaxed text-text-muted">
            Upload wav, mp3, ogg or flac (max 2 MiB). Playback uses paplay / pw-play / ffplay / mpv / aplay on Linux,
            afplay on macOS, winsound on Windows.
          </p>
        </div>
      </div>

      <div className="border-b border-border pb-6">
        <div className="mb-4">
          <h2 className="text-[13px] font-semibold tracking-widest uppercase text-text-secondary">Image context</h2>
          <p className="mt-1.5 max-w-2xl text-sm leading-relaxed text-text-secondary">
            Long agent sessions keep every screenshot from earlier turns, and providers reject a
            request once it carries too many images. Old images are replaced with a text
            placeholder before the request leaves the proxy. Saved values apply on the next request.
          </p>
        </div>

        <div className="space-y-4 border-y border-border py-3">
          <label className="flex cursor-pointer items-center gap-2 text-sm text-text-secondary">
            <input
              type="checkbox"
              checked={Boolean(imageLimits?.enable)}
              onChange={e => patchImageLimits({ enable: e.target.checked })}
              className="h-4 w-4 accent-brand"
            />
            Prune historical images
          </label>

          <div className="grid gap-3 lg:grid-cols-2">
            <div>
              <label className={labelCls}>Maximum images per request</label>
              <input
                type="number"
                min={1}
                max={1000}
                value={imageLimits?.max_images ?? 0}
                onChange={e => patchImageLimits({ max_images: Number(e.target.value) || 1 })}
                className={inputCls}
              />
            </div>
            <div>
              <label className={labelCls}>Always keep newest</label>
              <input
                type="number"
                min={1}
                max={50}
                value={imageLimits?.keep_recent ?? 0}
                onChange={e => patchImageLimits({ keep_recent: Number(e.target.value) || 1 })}
                className={inputCls}
              />
            </div>
            <div>
              <label className={labelCls}>Max image payload (bytes)</label>
              <input
                type="number"
                min={1}
                max={200000000}
                value={imageLimits?.max_bytes ?? 0}
                onChange={e => patchImageLimits({ max_bytes: Number(e.target.value) || 1 })}
                className={inputCls}
              />
            </div>
          </div>

          <label className="flex cursor-pointer items-center gap-2 text-sm text-text-secondary">
            <input
              type="checkbox"
              checked={Boolean(imageLimits?.placeholder)}
              onChange={e => patchImageLimits({ placeholder: e.target.checked })}
              className="h-4 w-4 accent-brand"
            />
            Leave a text placeholder where an image was removed
          </label>

          <div>
            <label className={labelCls}>Per-route overrides</label>
            {(['claude', 'codex'] as const).map(route => {
              const override = imageLimits?.routes?.[route] ?? {}
              const hasMax = override.max_images !== undefined
              const hasKeep = override.keep_recent !== undefined
              return (
                <div key={route} className="mt-2 flex flex-wrap items-end gap-3">
                  <span className="w-16 text-xs font-medium text-text-secondary">{route}</span>
                  <div className="w-28">
                    <label className={labelCls}>Max images</label>
                    <input
                      type="number"
                      min={1}
                      max={1000}
                      placeholder="inherit"
                      value={hasMax ? override.max_images : ''}
                      onChange={e => {
                        const text = e.target.value.trim()
                        patchRouteLimit(route, { max_images: text === '' ? undefined : Number(text) })
                      }}
                      className={inputCls}
                    />
                  </div>
                  <div className="w-28">
                    <label className={labelCls}>Keep newest</label>
                    <input
                      type="number"
                      min={1}
                      max={50}
                      placeholder="inherit"
                      value={hasKeep ? override.keep_recent : ''}
                      onChange={e => {
                        const text = e.target.value.trim()
                        patchRouteLimit(route, { keep_recent: text === '' ? undefined : Number(text) })
                      }}
                      className={inputCls}
                    />
                  </div>
                  {override.enable === false && (
                    <span className="rounded-full border border-border bg-surface-900 px-2 py-1 text-[11px] text-text-muted">pruning off</span>
                  )}
                </div>
              )
            })}
            <p className="mt-1.5 text-[11px] leading-relaxed text-text-muted">
              Route overrides use a key-router route key (<code className="font-mono">claude</code>, <code className="font-mono">codex</code>, a model alias or a custom provider id). Leave a field empty to inherit the value above.
            </p>
          </div>

          <p className="text-[11px] leading-relaxed text-text-muted">
            The newest images are never dropped, even above the cap — losing the screenshot the model is reasoning about is worse than a rejected request. Images the client marks as cached (<code className="font-mono">cache_control</code>) are pruned last.
          </p>

          <div className="flex justify-end">
            <button
              onClick={saveImageLimits}
              disabled={busy !== null || !imageDraft}
              className="h-9 rounded-full bg-brand px-4 text-xs font-medium text-white transition-colors hover:bg-brand-muted disabled:cursor-not-allowed disabled:opacity-40"
            >
              Save
            </button>
          </div>
        </div>
      </div>

      {error && <div className="border-l-2 border-danger pl-3 py-1 text-sm text-danger">{error}</div>}
      {notice && <div className="border-l-2 border-success pl-3 py-1 text-sm text-success">{notice}</div>}

      <p className="text-xs leading-relaxed text-text-muted">
        <code className="rounded border border-border bg-surface-850 px-1.5 py-0.5 font-mono">{data.secrets_path}</code> is gitignored and written with owner-only permissions.
        It is the only source for API keys.
      </p>
    </div>
  )
}
