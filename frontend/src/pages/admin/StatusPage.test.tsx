// Copyright (C) 2026 demigodmode
// SPDX-License-Identifier: AGPL-3.0-only

import { fireEvent, render, screen } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { describe, expect, it, vi } from 'vitest'
import StatusPage from './StatusPage'
import type { IndexUpgradeFailure, SourceStatus, WaitingForAgentSource } from '@/types/api'

let mockSources: SourceStatus[] = []
let mockLegacyMode = false
let mockIndexEmpty = false
let mockWaiting: WaitingForAgentSource[] = []
let mockUpgradeFailure: IndexUpgradeFailure | null = null
vi.mock('@/hooks/useApi', () => ({
  useHealth: () => ({ data: undefined, isLoading: false, error: null }),
  useStatus: () => ({
    data: { sources: mockSources, legacy_mode: mockLegacyMode, index_empty_without_rebuild: mockIndexEmpty, waiting_for_agents: mockWaiting, index_upgrade_failure: mockUpgradeFailure },
    isLoading: false,
    error: null,
  }),
}))

const base = {
  source_name: 'Docs',
  total_files: 10,
  successful: 10,
  failed: 0,
  skipped: 0,
  last_indexed_at: '2026-11-01T10:00:00Z',
  failed_files: [],
}

function renderStatus() {
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <StatusPage />
    </QueryClientProvider>,
  )
}

describe('StatusPage next scan', () => {
  it('shows the next scan for an interval or default schedule', () => {
    mockSources = [{ ...base, source_id: 'docs', scan_schedule: null, next_scan_at: '2026-11-04T10:00:00Z' }]
    renderStatus()
    expect(screen.getByText(/Next scan/)).toBeInTheDocument()
  })

  it('hides the next scan when no scan is queued', () => {
    mockSources = [{ ...base, source_id: 'docs', scan_schedule: null, next_scan_at: null }]
    renderStatus()
    expect(screen.queryByText(/Next scan/)).not.toBeInTheDocument()
  })
})

describe('StatusPage reindex errors', () => {
  it('shows why the last reindex of a source failed', () => {
    mockSources = [{
      ...base,
      source_id: 'docs',
      last_reindex_error: { message: 'Root path does not exist: /data/gone', at: '2026-11-01T10:00:00Z' },
    }]
    renderStatus()
    expect(screen.getByText(/Last reindex failed: Root path does not exist: \/data\/gone/)).toBeInTheDocument()
  })

  it('says nothing when the last reindex worked', () => {
    mockSources = [{ ...base, source_id: 'docs', last_reindex_error: null }]
    renderStatus()
    expect(screen.queryByText(/Last reindex failed/)).not.toBeInTheDocument()
  })
})

describe('StatusPage legacy mode note', () => {
  it('shows the deprecation note with a link to the migration guide in legacy mode', () => {
    mockSources = []
    mockLegacyMode = true
    renderStatus()
    expect(screen.getByText(/legacy mode is deprecated/i)).toBeInTheDocument()
    expect(screen.getByText(/removed in a future version/i)).toBeInTheDocument()
    expect(screen.getByRole('link', { name: /migration guide/i })).toHaveAttribute(
      'href',
      'https://onesearch.readthedocs.io/en/latest/getting-started/migrate-to-managed-meilisearch/',
    )
  })

  it('hides the note in managed mode', () => {
    mockSources = []
    mockLegacyMode = false
    renderStatus()
    expect(screen.queryByText(/legacy mode/i)).not.toBeInTheDocument()
  })
})

describe('StatusPage empty index note', () => {
  it('tells admins to run a full reindex when the index is empty and rebuilding is off', () => {
    mockSources = []
    mockLegacyMode = false
    mockIndexEmpty = true
    renderStatus()
    const note = screen.getByRole('note')
    expect(note).toHaveTextContent(/search index is empty/i)
    expect(note).toHaveTextContent(/automatic rebuilding is turned off/i)
    expect(note).toHaveTextContent(/full reindex/i)
    expect(note).toHaveTextContent(/sources page/i)
  })

  it('hides the note once the index has documents again', () => {
    mockSources = []
    mockLegacyMode = false
    mockIndexEmpty = false
    renderStatus()
    expect(screen.queryByText(/search index is empty/i)).not.toBeInTheDocument()
  })
})

describe('StatusPage upgrade failure note', () => {
  it('tells admins the in-place upgrade failed and what to do', () => {
    mockSources = []
    mockLegacyMode = false
    mockIndexEmpty = false
    mockWaiting = []
    mockUpgradeFailure = {
      task_uid: 7,
      message: 'upgrade broke',
      action: 'Restart OneSearch so Meilisearch runs the upgrade again.',
    }
    renderStatus()
    const note = screen.getByRole('note')
    expect(note).toHaveTextContent(/in-place upgrade failed/i)
    expect(note).toHaveTextContent('upgrade broke')
    expect(note).toHaveTextContent(/restart onesearch/i)
    mockUpgradeFailure = null
  })

  it('hides the note when the upgrade is fine', () => {
    mockUpgradeFailure = null
    renderStatus()
    expect(screen.queryByText(/in-place upgrade failed/i)).not.toBeInTheDocument()
  })
})

describe('StatusPage waiting for agents note', () => {
  it('lists the sources that rebuild once their agent is back online', () => {
    mockSources = []
    mockLegacyMode = false
    mockIndexEmpty = false
    mockWaiting = [
      { source_id: 'photos', source_name: 'Photos', agent_id: 'a1', agent_name: 'nas-box' },
      { source_id: 'music', source_name: 'Music', agent_id: 'a2', agent_name: 'laptop' },
    ]
    renderStatus()
    const note = screen.getByRole('note')
    expect(note).toHaveTextContent('2 sources will rebuild when their agent is back online')
    expect(note).toHaveTextContent('Photos (agent nas-box)')
    expect(note).toHaveTextContent('Music (agent laptop)')
  })

  it('uses the singular for one source', () => {
    mockWaiting = [{ source_id: 'photos', source_name: 'Photos', agent_id: 'a1', agent_name: 'nas-box' }]
    renderStatus()
    expect(screen.getByRole('note')).toHaveTextContent('1 source will rebuild when its agent is back online')
  })

  it('hides the note when no source is waiting', () => {
    mockWaiting = []
    renderStatus()
    expect(screen.queryByText(/will rebuild when (its|their) agent/)).not.toBeInTheDocument()
  })
})


describe('StatusPage indexing badge', () => {
  it('marks a source whose scan or reindex is running', () => {
    mockSources = [{ ...base, source_id: 'docs', indexing: true }]
    renderStatus()
    expect(screen.getByText('Indexing')).toBeInTheDocument()
  })

  it('does not mark a source that is idle', () => {
    mockSources = [{ ...base, source_id: 'docs', indexing: false }]
    renderStatus()
    expect(screen.queryByText('Indexing')).not.toBeInTheDocument()
  })
})

describe('StatusPage failed files clean action', () => {
  const failedFile = [{ path: 'notes.txt', error: 'boom' }]

  it('offers Clean for a local source with failed files', () => {
    mockSources = [{ ...base, source_id: 'docs', location_type: 'local', failed: 1, failed_files: failedFile }]
    renderStatus()
    fireEvent.click(screen.getByText('Docs'))
    expect(screen.getByRole('button', { name: 'Clean' })).toBeInTheDocument()
  })

  it('hides Clean for an agent source and points to a full reindex', () => {
    mockSources = [{ ...base, source_id: 'docs', location_type: 'agent', failed: 1, failed_files: failedFile }]
    renderStatus()
    fireEvent.click(screen.getByText('Docs'))
    expect(screen.queryByRole('button', { name: 'Clean' })).not.toBeInTheDocument()
    expect(screen.getByText('Run a full reindex to clean these up')).toBeInTheDocument()
  })
})
