import { useCallback, useEffect, useMemo, useState } from 'react'
import { ALL_CLIENT_KEYS, CLIENT_KEYS, CLIENT_META, IDE_KEYS, getClientState, type AnyClientKey, type IntegrationState } from './clientMeta'

function integrationTarget(key: AnyClientKey): string {
  return key === 'claude' ? 'claude-code' : key
}

function formatClientLabels(keys: AnyClientKey[]): string {
  const labels = keys.map(key => CLIENT_META[key].label)
  if (labels.length <= 2) return labels.join(' + ')
  return `${labels.length} clients`
}

function splitModel(target: string): { provider: string; short: string } {
  if (!target.includes('/')) return { provider: 'custom', short: target }
  const [provider, ...rest] = target.split('/')
  return { provider, short: rest.join('/') || target }
}

function ToggleSwitch({ checked, onChange, label }: {
  checked: boolean
  onChange: (next: boolean) => void
  label: string
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      aria-label={label}
      onClick={() => onChange(!checked)}
      className={`relative inline-flex h-5 w-9 shrink-0 items-center rounded-full border transition-colors ${
        checked
          ? 'border-success/50 bg-success'
          : 'border-border bg-surface-900 hover:border-text-muted'
      }`}
    >
      <span
        className={`inline-block h-3.5 w-3.5 rounded-full bg-white shadow-sm transition-transform duration-200 ${
          checked ? 'translate-x-[18px]' : 'translate-x-[2px]'
        }`}
      />
    </button>
  )
}

export default function ClientIntegrationPanel({ onStateChange }: {
  onStateChange?: (state: IntegrationState) => void
}) {
  const [clients, setClients] = useState<IntegrationState | null>(null)
  const [available, setAvailable] = useState<Record<string, string[]>>({})
  const [loadingModels, setLoadingModels] = useState(false)
  const [defaultModel, setDefaultModel] = useState('')
  const [selectedModels, setSelectedModels] = useState<string[]>([])
  const [search, setSearch] = useState('')
  const [showSelectedOnly, setShowSelectedOnly] = useState(false)
  const [busy, setBusy] = useState<string | null>(null)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')

  const applyState = useCallback((data: IntegrationState) => {
    setClients(data)
    setDefaultModel(data.default_model || '')
    setSelectedModels(data.selected || [])
    onStateChange?.(data)
  }, [onStateChange])

  const loadClients = useCallback(async () => {
    try {
      const res = await fetch('/api/client-integration')
      const data = await res.json()
      if (!res.ok) throw new Error(data.detail || `Request failed (${res.status})`)
      applyState(data)
    } catch (e: any) {
      setError(e.message || String(e))
    }
  }, [applyState])

  const loadModels = useCallback(async (force = false) => {
    setLoadingModels(true)
    try {
      const res = await fetch(`/api/available-models${force ? '?force=true' : ''}`)
      const data = await res.json()
      if (res.ok) setAvailable(data)
    } catch {
      // model list is advisory; keep whatever we have
    } finally {
      setLoadingModels(false)
    }
  }, [])

  useEffect(() => {
    loadClients()
    loadModels()
  }, [loadClients, loadModels])

  const allModels = useMemo(() => {
    const seen = new Set<string>()
    const out: string[] = []
    for (const [provider, ids] of Object.entries(available)) {
      for (const id of ids || []) {
        const target = `${provider}/${id}`
        if (!seen.has(target)) {
          seen.add(target)
          out.push(target)
        }
      }
    }
    for (const target of [...selectedModels, defaultModel]) {
      if (target && !seen.has(target)) {
        seen.add(target)
        out.push(target)
      }
    }
    return out.sort((a, b) => a.localeCompare(b))
  }, [available, selectedModels, defaultModel])

  const selectedSet = useMemo(() => new Set(selectedModels), [selectedModels])

  const visibleModels = useMemo(() => {
    const query = search.trim().toLowerCase()
    return allModels.filter(target => {
      if (showSelectedOnly && !selectedSet.has(target)) return false
      return !query || target.toLowerCase().includes(query)
    })
  }, [allModels, selectedSet, showSelectedOnly, search])

  const toggleModel = (target: string, checked: boolean) => {
    if (checked) {
      const next = selectedModels.includes(target) ? selectedModels : [...selectedModels, target]
      setSelectedModels(next)
      if (!defaultModel) setDefaultModel(target)
    } else {
      const next = selectedModels.filter(model => model !== target)
      setSelectedModels(next)
      if (defaultModel === target) setDefaultModel(next[0] || '')
    }
  }

  const chooseDefault = (target: string) => {
    if (target && selectedModels.includes(target)) setDefaultModel(target)
  }

  const defaultParts = defaultModel ? splitModel(defaultModel) : null

  const exposeAll = () => {
    setSelectedModels(allModels.slice())
    if (!defaultModel && allModels.length > 0) setDefaultModel(allModels[0])
  }

  const clearSelected = () => {
    const next = defaultModel ? [defaultModel] : []
    setSelectedModels(next)
  }

  const saveModels = async () => {
    setBusy('save')
    setError(''); setNotice('')
    try {
      const res = await fetch('/api/client-integration', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ default_model: defaultModel, selected: selectedModels }),
      })
      const data = await res.json().catch(() => ({}))
      if (!res.ok) throw new Error(typeof data.detail === 'string' ? data.detail : `Request failed (${res.status})`)
      applyState(data)
      setNotice('Shared models saved and synced to connected clients. Restart/reload the clients (or open a new session) to see them.')
    } catch (e: any) {
      setError(e.message || String(e))
    } finally {
      setBusy(null)
    }
  }

  const connectClients = async () => {
    if (!clients) return
    const targets = ALL_CLIENT_KEYS.filter(key => {
      const status = getClientState(clients, key)
      return status.installed !== false && !status.configured
    })
    if (targets.length === 0) return
    setBusy('connect')
    setError(''); setNotice('')
    try {
      for (const key of targets) {
        const res = await fetch(`/api/client-integration/${key}/connect`, { method: 'POST' })
        const data = await res.json().catch(() => ({}))
        if (!res.ok) throw new Error(typeof data.detail === 'string' ? data.detail : `Request failed (${res.status})`)
        applyState(data)
      }
      setNotice(`${formatClientLabels(targets)} connected to key-router. Restart/reload clients (or reload the IDE window for extension settings) to apply.`)
    } catch (e: any) {
      setError(e.message || String(e))
    } finally {
      setBusy(null)
    }
  }

  const syncClients = async () => {
    if (!clients) return
    const targets = ALL_CLIENT_KEYS.filter(key => {
      const status = getClientState(clients, key)
      return status.installed !== false && status.configured
    })
    if (targets.length === 0) return
    setBusy('sync')
    setError(''); setNotice('')
    try {
      let changed = false
      for (const key of targets) {
        const res = await fetch(`/api/client-integration/${key}/sync`, { method: 'POST' })
        const data = await res.json().catch(() => ({}))
        if (!res.ok) throw new Error(typeof data.detail === 'string' ? data.detail : `Request failed (${res.status})`)
        changed = changed || Boolean(data.changed)
        applyState(data)
      }
      const labels = formatClientLabels(targets)
      setNotice(changed
        ? `${labels} configs updated. Restart/reload the clients to pick them up.`
        : `${labels} configs are already up to date.`)
    } catch (e: any) {
      setError(e.message || String(e))
    } finally {
      setBusy(null)
    }
  }

  const removeClient = async (key: AnyClientKey) => {
    const meta = CLIENT_META[key]
    if (!confirm(`Remove key-router from ${meta.label}? It will use its own account again.`)) return
    setBusy(`remove-${key}`)
    setError(''); setNotice('')
    try {
      const res = await fetch(`/api/settings/integrations/${integrationTarget(key)}`, { method: 'DELETE' })
      const data = await res.json().catch(() => ({}))
      if (!res.ok) throw new Error(typeof data.detail === 'string' ? data.detail : `Request failed (${res.status})`)
      await loadClients()
      setNotice(`Removed key-router from ${meta.label}.`)
    } catch (e: any) {
      setError(e.message || String(e))
    } finally {
      setBusy(null)
    }
  }

  const removeConfiguredClients = async () => {
    if (!clients) return
    const targets = ALL_CLIENT_KEYS.filter(key => getClientState(clients, key).configured)
    if (targets.length === 0) return
    const labels = targets.map(key => CLIENT_META[key].label)
    const prompt = labels.length > 1
      ? `Remove key-router from ${labels.join(', ')}? They will use their own accounts again.`
      : `Remove key-router from ${labels[0]}? It will use its own account again.`
    if (!confirm(prompt)) return
    setBusy('remove')
    setError(''); setNotice('')
    try {
      for (const key of targets) {
        const res = await fetch(`/api/settings/integrations/${integrationTarget(key)}`, { method: 'DELETE' })
        const data = await res.json().catch(() => ({}))
        if (!res.ok) throw new Error(typeof data.detail === 'string' ? data.detail : `Request failed (${res.status})`)
      }
      await loadClients()
      setNotice(`Removed key-router from ${formatClientLabels(targets)}.`)
    } catch (e: any) {
      setError(e.message || String(e))
    } finally {
      setBusy(null)
    }
  }

  if (!clients) {
    return <div className="border-b border-border py-6 text-sm text-text-muted">{error || 'Loading client integration…'}</div>
  }

  const installedKeys = ALL_CLIENT_KEYS.filter(key => getClientState(clients, key).installed !== false)
  const configuredKeys = ALL_CLIENT_KEYS.filter(key => getClientState(clients, key).configured)
  const connectTargets = installedKeys.filter(key => !getClientState(clients, key).configured)
  const syncTargets = configuredKeys.filter(key => getClientState(clients, key).installed !== false)
  const anyConnected = configuredKeys.length > 0
  const connectLabel = connectTargets.length === 0
    ? ''
    : connectTargets.length <= 2
      ? `Connect ${connectTargets.map(key => CLIENT_META[key].label).join(' + ')}`
      : `Connect ${connectTargets.length} clients`
  const syncLabel = syncTargets.length === 0
    ? 'Sync'
    : syncTargets.length === 1
      ? `Sync ${CLIENT_META[syncTargets[0]].label}`
      : syncTargets.length === 2
        ? 'Sync both'
        : 'Sync all'

  const renderClientRow = (key: AnyClientKey) => {
    const meta = CLIENT_META[key]
    const status = getClientState(clients, key)
    const notInstalled = status.installed === false
    const connected = !notInstalled && status.configured
    const description = status.config_path
      ? `${status.config_path} · ${meta.hint}`
      : meta.hint
    return (
      <div key={key} className={`flex items-center justify-between gap-3 py-3 sm:px-4 sm:first:pl-0 sm:last:pr-0 ${notInstalled ? 'opacity-60' : ''}`}>
        <div className="flex min-w-0 items-center gap-3">
          <img src={meta.icon} alt="" className="h-6 w-6 shrink-0 object-contain" draggable={false} />
          <div className="min-w-0">
            <p className="text-sm font-medium text-text-primary">{meta.label}</p>
            <p className="mt-0.5 truncate text-[11px] text-text-muted" title={description}>{description}</p>
          </div>
        </div>
        <div className="flex shrink-0 items-center gap-3">
          <span
            title={notInstalled ? `${meta.label} is not installed on this machine.` : undefined}
            className={`inline-flex items-center gap-1.5 rounded-full border px-2 py-0.5 text-[10px] font-medium uppercase tracking-wider ${
              connected
                ? 'border-success/30 bg-success/10 text-success'
                : 'border-border bg-surface-900 text-text-muted'
            }`}
          >
            <span className={`h-1.5 w-1.5 rounded-full ${connected ? 'bg-success' : 'bg-text-muted'}`} />
            {notInstalled ? 'Not installed' : connected ? 'Connected' : 'Not connected'}
          </span>
          {status.configured && (
            <button
              type="button"
              onClick={() => removeClient(key)}
              disabled={busy !== null}
              title={`Remove key-router from ${meta.label}`}
              className="text-[11px] font-medium text-text-muted transition-colors hover:text-danger disabled:cursor-not-allowed disabled:opacity-40"
            >
              {busy === `remove-${key}` ? 'Removing…' : 'Remove'}
            </button>
          )}
        </div>
      </div>
    )
  }

  return (
    <div className="space-y-0">
      {(error || notice) && (
        <div className={`border-l-2 pl-3 py-1 text-sm ${
          error ? 'border-danger text-danger' : 'border-success text-success'
        }`}>
          {error || notice}
        </div>
      )}

      <div className="border-b border-border pb-6">
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div>
            <h2 className="text-[13px] font-semibold tracking-widest uppercase text-text-secondary">Connect clients</h2>
            <p className="mt-1.5 max-w-2xl text-sm leading-relaxed text-text-secondary">
              Connect Claude Code, Codex and supported editors to key-router with the shared model pool below.
              IDE Connect sets the Claude Code extension's `disableLoginPrompt` setting (reload the IDE window
              to apply); Codex extension uses the Codex connection above. Clients that are not installed are
              shown as Not installed and cannot be connected.
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            {connectTargets.length > 0 && (
              <button
                onClick={connectClients}
                disabled={busy !== null}
                className="h-9 rounded-full bg-brand px-4 text-xs font-medium text-white transition-colors hover:bg-brand-muted disabled:cursor-not-allowed disabled:opacity-40"
              >
                {busy === 'connect' ? 'Connecting…' : connectLabel}
              </button>
            )}
            <button
              onClick={syncClients}
              disabled={busy !== null || syncTargets.length === 0}
              className="h-9 rounded-full border border-border bg-surface-850 px-4 text-xs font-medium text-text-secondary transition-colors hover:bg-surface-800 disabled:cursor-not-allowed disabled:opacity-40"
            >
              {busy === 'sync' ? 'Syncing…' : syncLabel}
            </button>
            {anyConnected && (
              <button
                onClick={removeConfiguredClients}
                disabled={busy !== null}
                className="h-9 rounded-full border border-border bg-surface-850 px-4 text-xs font-medium text-text-muted transition-colors hover:border-danger/40 hover:text-danger disabled:cursor-not-allowed disabled:opacity-40"
              >
                Remove key-router
              </button>
            )}
          </div>
        </div>

        <div className="mt-4 grid border-t border-border divide-y divide-border sm:grid-cols-2 sm:divide-x sm:divide-y-0">
          {CLIENT_KEYS.map(key => renderClientRow(key))}
        </div>
        <div className="grid border-t border-border divide-y divide-border sm:grid-cols-3 sm:divide-x sm:divide-y-0">
          {IDE_KEYS.map(key => renderClientRow(key))}
        </div>
      </div>

      <div className="pt-6">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h2 className="text-[13px] font-semibold tracking-widest uppercase text-text-secondary">Shared model pool</h2>
            <p className="mt-1.5 max-w-2xl text-sm leading-relaxed text-text-secondary">
              Exposed models appear in both clients' native pickers. The default can only be one of the exposed models.
            </p>
          </div>
          <button
            onClick={() => loadModels(true)}
            disabled={loadingModels}
            className="h-9 rounded-full border border-border bg-surface-850 px-4 text-xs font-medium text-text-secondary transition-colors hover:bg-surface-800 disabled:opacity-40"
          >
            {loadingModels ? 'Refreshing models…' : 'Refresh model list'}
          </button>
        </div>

        <div className="mt-5 flex flex-wrap items-end gap-3 border-b border-border pb-4">
          <div className="min-w-[240px] flex-1">
            <p className="mb-1.5 text-[11px] font-medium tracking-widest uppercase text-text-muted">Default model</p>
            <div className="flex h-9 items-center gap-2 border-b border-border text-sm" title={defaultModel || undefined}>
              {defaultParts ? (
                <>
                  <span className="shrink-0 text-[10px] font-medium uppercase tracking-wider text-text-muted">
                    {defaultParts.provider}
                  </span>
                  <span className="truncate text-text-primary">{defaultParts.short}</span>
                </>
              ) : (
                <span className="text-text-muted">Select a model in the list below</span>
              )}
            </div>
          </div>
          <div className="flex items-center gap-2">
            <button
              onClick={exposeAll}
              disabled={allModels.length === 0}
              className="h-9 rounded-full border border-border bg-surface-900 px-4 text-xs font-medium text-text-secondary transition-colors hover:bg-surface-800 disabled:opacity-40"
            >
              Expose all ({allModels.length})
            </button>
            <button
              onClick={clearSelected}
              className="h-9 rounded-full border border-border bg-surface-900 px-4 text-xs font-medium text-text-muted transition-colors hover:text-danger"
            >
              Only default
            </button>
            <span className="px-3 py-1.5 text-xs text-text-muted">
              {selectedModels.length} exposed
            </span>
          </div>
        </div>

        <div className="mt-4 border-y border-border">
          <div className="flex flex-wrap items-center gap-2 border-b border-border py-3">
            <input
              value={search}
              onChange={e => setSearch(e.target.value)}
              placeholder="Filter models by provider or id…"
              className="h-9 min-w-[220px] flex-1 rounded-lg border border-border bg-surface-900 px-3 text-sm text-text-primary placeholder:text-text-muted focus:outline-none focus:ring-2 focus:ring-brand/30 focus:border-brand"
            />
            <label className="inline-flex cursor-pointer items-center gap-1.5 text-xs text-text-muted">
              <input
                type="checkbox"
                checked={showSelectedOnly}
                onChange={e => setShowSelectedOnly(e.target.checked)}
              />
              Selected only
            </label>
          </div>

          <div className="grid grid-cols-[minmax(0,1fr)_112px_64px] items-center gap-3 border-b border-border py-2 text-[10px] font-medium uppercase tracking-widest text-text-muted">
            <span>Model</span>
            <span className="text-center">Default</span>
            <span className="text-right">On</span>
          </div>

          <div className="max-h-[420px] overflow-y-auto divide-y divide-border/60">
            {visibleModels.length === 0 ? (
              <div className="py-8 text-center text-sm text-text-muted">
                {allModels.length === 0 ? 'No models fetched yet. Press Refresh model list.' : 'No models match this filter.'}
              </div>
            ) : (
              visibleModels.map(target => {
                const { provider, short } = splitModel(target)
                const isSelected = selectedSet.has(target)
                const isDefault = defaultModel === target
                return (
                  <div
                    key={target}
                    className="grid grid-cols-[minmax(0,1fr)_112px_64px] items-center gap-3 py-2.5 transition-colors hover:bg-surface-800/40"
                  >
                    <div className="flex min-w-0 items-center gap-2.5">
                      <span className="w-[112px] shrink-0 truncate text-[10px] font-medium uppercase tracking-wider text-text-muted">
                        {provider}
                      </span>
                      <div className="min-w-0">
                        <p className="truncate text-sm text-text-primary" title={target}>{short}</p>
                        <p className="truncate font-mono text-[10px] text-text-muted" title={target}>{target}</p>
                      </div>
                    </div>
                    <div className="flex justify-center">
                      {isSelected ? (
                        isDefault ? (
                          <span className="text-[10px] font-medium uppercase tracking-wider text-brand">
                            Default
                          </span>
                        ) : (
                          <button
                            type="button"
                            onClick={() => chooseDefault(target)}
                            className="text-[10px] font-medium text-text-muted transition-colors hover:text-brand hover:underline"
                          >
                            Set default
                          </button>
                        )
                      ) : (
                        <span className="text-xs text-text-muted">—</span>
                      )}
                    </div>
                    <div className="flex justify-end">
                      <ToggleSwitch
                        checked={isSelected}
                        onChange={next => toggleModel(target, next)}
                        label={`Expose ${target}`}
                      />
                    </div>
                  </div>
                )
              })
            )}
          </div>
        </div>

        <div className="mt-4 flex flex-wrap items-center justify-between gap-3 border-t border-border pt-4">
          <p className="text-xs leading-relaxed text-text-muted">
            Saving writes the shared list into both Claude Code and Codex configs immediately.
          </p>
          <button
            onClick={saveModels}
            disabled={busy !== null || !defaultModel}
            className="h-9 rounded-full bg-brand px-4 text-xs font-medium text-white transition-colors hover:bg-brand-muted disabled:cursor-not-allowed disabled:opacity-40"
          >
            {busy === 'save' ? 'Saving…' : 'Save shared models'}
          </button>
        </div>
      </div>
    </div>
  )
}
