// Copyright (C) 2026 demigodmode
// SPDX-License-Identifier: AGPL-3.0-only

import { Loader2 } from 'lucide-react'
import { useIndexRebuild } from '@/hooks/useApi'

/**
 * Shown to everyone while the server rebuilds the search index on its own, after an
 * upgrade that couldn't keep the old index or after the index volume went missing.
 */
export function IndexRebuildBanner() {
  const { data } = useIndexRebuild()
  if (!data || data.state !== 'running') return null

  const details = [`${data.completed_sources} of ${data.total_sources} sources done`]
  if (data.waiting_sources > 0) details.push(`${data.waiting_sources} waiting for ${data.waiting_sources === 1 ? 'its' : 'their'} agent`)

  return (
    <div role="status" className="border-b border-border/50 bg-brand/10 text-sm text-foreground">
      <div className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 py-2 flex items-center gap-2">
        <Loader2 className="h-4 w-4 shrink-0 animate-spin text-brand motion-reduce:animate-none" aria-hidden="true" />
        <span>
          Rebuilding the search index. Results are incomplete until it finishes ({details.join(', ')}).
        </span>
      </div>
    </div>
  )
}
