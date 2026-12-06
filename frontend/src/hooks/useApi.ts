// Copyright (C) 2025 demigodmode
// SPDX-License-Identifier: AGPL-3.0-only

/**
 * TanStack Query hooks for API data fetching
 */

import { useInfiniteQuery, useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { useCallback, useEffect, useRef } from 'react'
import {
  getSources,
  getSource,
  createSource,
  updateSource,
  testSourcePath,
  deleteSource,
  reindexSource,
  searchDocuments,
  getDocument,
  getDocumentRawText,
  getStatus,
  getHealth,
  getAppSettings,
  updateAppSettings,
  getIndexRebuild,
  queryKeys,
  getAgents, getAgent, createAgentEnrollment, approveAgent, disableAgent, revokeAgent, updateAgentProcessingMode,
  getLocalSourceRoots, listSourceBatches,
  listUsers, createUser, updateUser, resetUserPassword, deleteUser, listUserTokens, revokeUserToken,
  listAuditEvents,
  listApiTokens, createApiToken, revokeApiToken,
} from '@/lib/api'
import type {
  AuditQuery,
  CreateApiTokenRequest,
  CreateUserRequest,
  ResetUserPasswordRequest,
  UpdateUserRequest,
  SourceCreate,
  SourceUpdate,
  SearchQuery,
  AppSettingsUpdate,
  ProcessingMode,
  SourcePathTestRequest,
} from '@/types/api'

// ============================================================================
// Health & Status Hooks
// ============================================================================

/**
 * Hook for health check
 */
export function useHealth() {
  return useQuery({
    queryKey: queryKeys.health,
    queryFn: getHealth,
    refetchInterval: 30000, // Refetch every 30 seconds
    staleTime: 10000,
  })
}

/**
 * Hook for indexing status
 */
export function useStatus() {
  return useQuery({
    queryKey: queryKeys.status,
    queryFn: getStatus,
    refetchInterval: (query) => (query.state.data?.sources.some((s) => s.indexing) ? 3000 : 30000),
    staleTime: 10000,
  })
}

/**
 * Automatic index rebuild progress. Polls every few seconds while one runs, and rarely otherwise.
 */
export function useIndexRebuild() {
  return useQuery({
    queryKey: queryKeys.indexRebuild,
    queryFn: getIndexRebuild,
    refetchInterval: (query) => (query.state.data?.state === 'running' ? 5000 : 60000),
  })
}

// ============================================================================
// App Settings Hooks
// ============================================================================

export function useAppSettings() {
  return useQuery({
    queryKey: queryKeys.appSettings,
    queryFn: getAppSettings,
  })
}

export function useUpdateAppSettings() {
  const queryClient = useQueryClient()

  return useMutation({
    mutationFn: (data: AppSettingsUpdate) => updateAppSettings(data),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.appSettings })
      queryClient.invalidateQueries({ queryKey: queryKeys.sources })
    },
  })
}

export function useLocalSourceRoots() {
  return useQuery({
    queryKey: queryKeys.localSourceRoots,
    queryFn: getLocalSourceRoots,
    staleTime: 60000,
  })
}

export function useAgents() { return useQuery({ queryKey: queryKeys.agents, queryFn: getAgents }) }
export function useAgent(id: string) { return useQuery({ queryKey: queryKeys.agent(id), queryFn: () => getAgent(id), enabled: !!id }) }
function useAgentAction<T>(mutationFn: (value: T) => Promise<unknown>) {
  const queryClient = useQueryClient()
  return useMutation({ mutationFn, onSuccess: () => queryClient.invalidateQueries({ queryKey: queryKeys.agents }) })
}
export function useCreateAgentEnrollment() {
  const queryClient = useQueryClient()
  return useMutation({ mutationFn: createAgentEnrollment, onSuccess: () => queryClient.invalidateQueries({ queryKey: queryKeys.agents }) })
}
export function useApproveAgent() { return useAgentAction(approveAgent) }
export function useDisableAgent() { return useAgentAction(disableAgent) }
export function useRevokeAgent() {
  return useAgentAction(({ id, deleteSources }: { id: string; deleteSources?: boolean }) => revokeAgent(id, deleteSources))
}
export function useInvalidateAgentCaches() {
  const queryClient = useQueryClient()
  return () => {
    queryClient.invalidateQueries({ queryKey: queryKeys.agents })
    queryClient.invalidateQueries({ queryKey: queryKeys.sources })
    queryClient.invalidateQueries({ queryKey: ['search'] })
  }
}
export function useUpdateAgentProcessingMode() { return useAgentAction(({ id, mode }: { id: string; mode: ProcessingMode }) => updateAgentProcessingMode(id, mode)) }

/**
 * Runs `callback` a handful of times over a bounded window (instead of a
 * permanent refetchInterval), so a just-enabled/disabled agent's row has a
 * few chances to pick up its next heartbeat without polling forever.
 * Each call to the returned function clears any timers from a previous call
 * and starts a fresh schedule; timers are also cleared on unmount.
 */
export function useBoundedAgentRefresh() {
  const timers = useRef<ReturnType<typeof setTimeout>[]>([])

  const clear = useCallback(() => {
    timers.current.forEach((timer) => clearTimeout(timer))
    timers.current = []
  }, [])

  const schedule = useCallback(
    (callback: () => void, delaysMs: number[]) => {
      clear()
      timers.current = delaysMs.map((delay) => setTimeout(callback, delay))
    },
    [clear],
  )

  useEffect(() => clear, [clear])

  return schedule
}

// ============================================================================
// Sources Hooks
// ============================================================================

/**
 * Hook to fetch all sources
 */
export function useSources() {
  return useQuery({
    queryKey: queryKeys.sources,
    queryFn: getSources,
  })
}

/**
 * Hook to fetch a single source
 */
export function useSource(id: string) {
  return useQuery({
    queryKey: queryKeys.source(id),
    queryFn: () => getSource(id),
    enabled: !!id,
  })
}

/**
 * Hook to create a new source
 */
export function useCreateSource() {
  const queryClient = useQueryClient()

  return useMutation({
    mutationFn: (data: SourceCreate) => createSource(data),
    onSuccess: () => {
      // Invalidate sources list to refetch
      queryClient.invalidateQueries({ queryKey: queryKeys.sources })
    },
  })
}

/**
 * Hook to update a source
 */
export function useUpdateSource() {
  const queryClient = useQueryClient()

  return useMutation({
    mutationFn: ({ id, data }: { id: string; data: SourceUpdate }) =>
      updateSource(id, data),
    onSuccess: (_, { id }) => {
      queryClient.invalidateQueries({ queryKey: queryKeys.sources })
      queryClient.invalidateQueries({ queryKey: queryKeys.source(id) })
    },
  })
}

/**
 * Hook to test a source path before saving
 */
export function useTestSourcePath() {
  return useMutation({
    mutationFn: (data: SourcePathTestRequest) => testSourcePath(data),
  })
}

/**
 * Hook to delete a source
 */
export function useDeleteSource() {
  const queryClient = useQueryClient()

  return useMutation({
    mutationFn: (id: string) => deleteSource(id),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.sources })
      queryClient.invalidateQueries({ queryKey: queryKeys.status })
    },
  })
}

/**
 * Hook to trigger reindex
 * @param full - If true, wipe and rebuild entire index
 */
export function useReindexSource() {
  const queryClient = useQueryClient()

  return useMutation({
    mutationFn: ({ id, full = false }: { id: string; full?: boolean }) =>
      reindexSource(id, full),
    onSuccess: () => {
      // Invalidate both sources (for updated_at) and status (for indexing info)
      queryClient.invalidateQueries({ queryKey: queryKeys.sources })
      queryClient.invalidateQueries({ queryKey: queryKeys.status })
    },
  })
}

// ============================================================================
// Users Hooks (admin)
// ============================================================================

export function useUsers() {
  return useQuery({ queryKey: queryKeys.users, queryFn: listUsers })
}

/**
 * Audit entries for the given filters. fetchNextPage loads the next (older) page.
 */
export function useAuditEvents(filters: Omit<AuditQuery, 'before'>) {
  return useInfiniteQuery({
    queryKey: queryKeys.audit(filters),
    queryFn: ({ pageParam }) => listAuditEvents(pageParam === undefined ? filters : { ...filters, before: pageParam }),
    initialPageParam: undefined as number | undefined,
    getNextPageParam: (lastPage) => lastPage.next_before ?? undefined,
  })
}

export function useCreateUser() {
  const queryClient = useQueryClient()

  return useMutation({
    mutationFn: (data: CreateUserRequest) => createUser(data),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.users })
    },
  })
}

export function useUpdateUser() {
  const queryClient = useQueryClient()

  return useMutation({
    mutationFn: ({ id, data }: { id: number; data: UpdateUserRequest }) => updateUser(id, data),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.users })
    },
  })
}

export function useResetUserPassword() {
  const queryClient = useQueryClient()

  return useMutation({
    mutationFn: ({ id, data }: { id: number; data: ResetUserPasswordRequest }) => resetUserPassword(id, data),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.users })
    },
  })
}

export function useDeleteUser() {
  const queryClient = useQueryClient()

  return useMutation({
    mutationFn: (id: number) => deleteUser(id),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.users })
    },
  })
}

export function useUserTokens(userId: number | undefined) {
  return useQuery({
    queryKey: queryKeys.userTokens(userId ?? 0),
    queryFn: () => listUserTokens(userId as number),
    enabled: userId !== undefined,
  })
}

export function useRevokeUserToken() {
  const queryClient = useQueryClient()

  return useMutation({
    mutationFn: ({ userId, tokenId }: { userId: number; tokenId: number }) => revokeUserToken(userId, tokenId),
    onSuccess: (_data, { userId }) => {
      queryClient.invalidateQueries({ queryKey: queryKeys.userTokens(userId) })
    },
  })
}

// ============================================================================
// API Token Hooks (your own)
// ============================================================================

export function useApiTokens() {
  return useQuery({ queryKey: queryKeys.apiTokens, queryFn: listApiTokens })
}

export function useCreateApiToken() {
  const queryClient = useQueryClient()

  return useMutation({
    mutationFn: (data: CreateApiTokenRequest) => createApiToken(data),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.apiTokens })
    },
  })
}

export function useRevokeApiToken() {
  const queryClient = useQueryClient()

  return useMutation({
    mutationFn: (id: number) => revokeApiToken(id),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.apiTokens })
    },
  })
}

// ============================================================================
// Search Hook
// ============================================================================

/**
 * Hook for search
 * Only executes when query string is non-empty
 */
export function useSearch(query: SearchQuery) {
  return useQuery({
    queryKey: queryKeys.search(query),
    queryFn: () => searchDocuments(query),
    enabled: query.q.length > 0,
    staleTime: 60000, // Cache search results for 1 minute
  })
}

// ============================================================================
// Document Hook
// ============================================================================

/**
 * Hook to fetch a single document by ID
 */
export function useDocument(id: string) {
  return useQuery({
    queryKey: queryKeys.document(id),
    queryFn: () => getDocument(id),
    enabled: !!id,
    staleTime: 300000, // Cache document for 5 minutes
  })
}

export function useDocumentRawText(id: string, modifiedAt: number, enabled: boolean, maxBytes: number) {
  return useQuery({
    queryKey: queryKeys.documentRaw(id, modifiedAt, maxBytes),
    queryFn: () => getDocumentRawText(id, maxBytes),
    enabled: enabled && !!id,
    staleTime: 300000,
    retry: false,
  })
}

export function useSourceBatches() {
  return useQuery({ queryKey: ['sources', 'batches'], queryFn: () => listSourceBatches() })
}
