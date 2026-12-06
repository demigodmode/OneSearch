// Copyright (C) 2026 demigodmode
// SPDX-License-Identifier: AGPL-3.0-only

import { render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { IndexRebuildBanner } from './IndexRebuildBanner'
import type { IndexRebuildStatus } from '@/types/api'

let rebuild: IndexRebuildStatus | undefined
vi.mock('@/hooks/useApi', () => ({ useIndexRebuild: () => ({ data: rebuild }) }))

const running = (overrides: Partial<IndexRebuildStatus> = {}): IndexRebuildStatus => ({
  state: 'running',
  total_sources: 5,
  completed_sources: 2,
  waiting_sources: 0,
  started_at: '2026-10-07T00:00:00+00:00',
  ...overrides,
})

describe('IndexRebuildBanner', () => {
  it('shows nothing when no rebuild is running', () => {
    rebuild = { state: 'idle', total_sources: 0, completed_sources: 0, waiting_sources: 0, started_at: null }
    const { container } = render(<IndexRebuildBanner />)
    expect(container).toBeEmptyDOMElement()
  })

  it('shows nothing before the status has loaded', () => {
    rebuild = undefined
    const { container } = render(<IndexRebuildBanner />)
    expect(container).toBeEmptyDOMElement()
  })

  it('says the index is being rebuilt, with how many sources are done', () => {
    rebuild = running()
    render(<IndexRebuildBanner />)
    const banner = screen.getByRole('status')
    expect(banner).toHaveTextContent('Rebuilding the search index')
    expect(banner).toHaveTextContent('Results are incomplete until it finishes')
    expect(banner).toHaveTextContent('2 of 5 sources done')
  })

  it('hides the banner when the only thing left is sources waiting on offline agents', () => {
    rebuild = running({ state: 'waiting_for_agents', completed_sources: 4, waiting_sources: 1 })
    const { container } = render(<IndexRebuildBanner />)
    expect(container).toBeEmptyDOMElement()
  })

  it('counts sources waiting on their agent', () => {
    rebuild = running({ completed_sources: 1, waiting_sources: 2 })
    render(<IndexRebuildBanner />)
    expect(screen.getByRole('status')).toHaveTextContent('2 waiting for their agent')
  })

  it('says its agent when one source is waiting', () => {
    rebuild = running({ completed_sources: 1, waiting_sources: 1 })
    render(<IndexRebuildBanner />)
    expect(screen.getByRole('status')).toHaveTextContent('1 waiting for its agent')
  })

  it('leaves out the waiting count when nothing is waiting', () => {
    rebuild = running()
    render(<IndexRebuildBanner />)
    expect(screen.getByRole('status')).not.toHaveTextContent('waiting')
  })
})
