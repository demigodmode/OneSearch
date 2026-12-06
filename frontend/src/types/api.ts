// Copyright (C) 2025 demigodmode
// SPDX-License-Identifier: AGPL-3.0-only

/**
 * TypeScript types matching backend Pydantic schemas
 * Keep in sync with backend/app/schemas.py
 */

// ============================================================================
// Document Types
// ============================================================================

/**
 * Normalized document structure from Meilisearch
 */
export interface Document {
  id: string // Format: "{source_id}--{path_hash}" (SHA256 truncated to 12 chars)
  source_id: string
  source_name: string
  path: string
  basename: string
  extension: string
  type: string // File type: text, markdown, pdf, etc.
  size_bytes: number
  modified_at: number // Unix timestamp
  indexed_at: number // Unix timestamp
  content: string // Extracted full text
  title?: string // Extracted or derived title
  metadata: Record<string, unknown>
}

// ============================================================================
// Source Types
// ============================================================================

export type ScheduleType = 'cron' | 'interval'
export type IntervalUnit = 'minutes' | 'hours' | 'days'

export interface ScheduleConfig {
  schedule_type: ScheduleType
  scan_schedule?: string | null
  interval_value?: number | null
  interval_unit?: IntervalUnit | null
}

/**
 * Base source properties
 */
export interface SourceBase {
  name: string
  root_path: string
  include_patterns?: string[] | null
  exclude_patterns?: string[] | null
  scan_schedule?: string | null
  schedule_type?: ScheduleType
  interval_value?: number | null
  interval_unit?: IntervalUnit | null
  use_default_schedule?: boolean
  location_type?: 'local' | 'agent'
  agent_id?: string | null
  processing_mode?: ProcessingMode | null
}

/**
 * Request body for creating a new source
 */
export interface SourceCreate extends SourceBase {
  id?: string // Auto-generated if not provided
  path_validation_job_id?: string | null
}

/**
 * Request body for updating a source (all fields optional)
 */
export interface SourceUpdate {
  path_validation_job_id?: string | null
  name?: string
  root_path?: string
  include_patterns?: string[] | null
  exclude_patterns?: string[] | null
  scan_schedule?: string | null
  schedule_type?: ScheduleType
  interval_value?: number | null
  interval_unit?: IntervalUnit | null
  use_default_schedule?: boolean
  location_type?: 'local' | 'agent'
  agent_id?: string | null
  processing_mode?: ProcessingMode | null
}

/**
 * Source response from API
 */
export interface Source extends SourceBase {
  id: string
  created_at: string // ISO datetime string
  updated_at: string // ISO datetime string
  last_scan_at?: string | null
  next_scan_at?: string | null
  effective_schedule?: ScheduleConfig | null
  agent_name?: string | null
  agent_status?: string | null
}

export interface SourcePathTestRequest {
  root_path: string
  location_type?: 'local' | 'agent'
  agent_id?: string | null
}

export type SourcePathTestStatus = 'pending' | 'claimed' | 'running' | 'cancelling' | 'completed' | 'failed' | 'cancelled'

export interface SourcePathTestResponse {
  path: string
  ok: boolean
  exists: boolean
  is_directory: boolean
  readable: boolean
  inside_allowed_roots: boolean
  allowed_roots: string[]
  looks_like_host_path: boolean
  message: string
  hint?: string | null
  job_id?: string | null
  status?: SourcePathTestStatus | null
}

export interface SourceBrowseRequest {
  agent_id: string
  root_id: string
  path: string
}

export interface SourceBrowseEntry {
  name: string
  path: string
}

export type SourceBrowseStatus = 'pending' | 'claimed' | 'running' | 'cancelling' | 'completed' | 'failed' | 'cancelled'

export interface SourceBrowseResponse {
  job_id: string
  status: SourceBrowseStatus
  root_id: string
  path: string
  entries: SourceBrowseEntry[]
  truncated: boolean
  error?: string | null
}

export interface LocalSourceRoot {
  root_id: string
  path: string
  label: string
}

export interface LocalSourceRootsResponse {
  browse_available: boolean
  roots: LocalSourceRoot[]
}

export interface LocalBrowseResponse {
  root_id: string
  path: string
  entries: SourceBrowseEntry[]
  truncated: boolean
}

export type AgentStatus = 'pending' | 'online' | 'offline' | 'degraded' | 'disabled' | 'revoked'
export type ProcessingMode = 'on_agent' | 'on_server'
export interface AllowedRoot { root_id: string; path: string; label?: string }
/** Shared agent-protocol directory entry; no completed browse-list endpoint exists yet. */
export interface DirectoryEntry {
  name: string
  path: string
  is_directory: boolean
  size_bytes?: number | null
  modified_at?: number | null
}
export interface AgentAdminSummary { attached_sources: number; indexed_documents: number; pending_jobs: number; active_jobs: number; failed_jobs: number; earliest_next_scan_at: string | null }
export interface AgentAdminHealth { code: 'recent_indexing_failures'; affected_sources: number; truncated: boolean; observed_at: string }
export interface AgentUpdateReport { auto_update: boolean; runtime_kind: 'native' | 'docker'; status: 'not_checked' | 'current' | 'available' | 'error' | 'not_configured'; available_version: string | null; checked_at: string | number; error_code: 'network' | 'invalid_manifest' | 'incompatible' | 'install_unavailable' | 'install_failed' | null }
export interface AgentSourceSummary { id: string; name: string; root_path: string; next_scan_at: string | null }
export interface AgentJobSummary { id: string; kind: string; reason: string | null; status: string; source_id: string | null; created_at: string; completed_at: string | null; error: string | null }
export interface Agent {
  id: string; name: string; platform: string; version: string; protocol_version: number
  allowed_roots: AllowedRoot[]; default_processing_mode: ProcessingMode; auto_update: boolean | null; update_report?: AgentUpdateReport | null
  status: AgentStatus; approved_at: string | null; last_seen_at: string | null
  disabled_at: string | null; created_at: string; updated_at: string
  health: AgentAdminHealth | null
  summary: AgentAdminSummary
}
export interface AgentDetails extends Agent { sources: AgentSourceSummary[]; recent_jobs: AgentJobSummary[] }
export interface AgentEnrollment { code: string; expires_at: string }

// ============================================================================
// Search Types
// ============================================================================

/**
 * Search query request
 */
export interface SearchQuery {
  q: string
  source_id?: string
  type?: string
  limit?: number // 1-100, default 20
  offset?: number // default 0
  sort?: string
  snippet_length?: number // 50-1000, default 300
}

/**
 * Individual search result
 */
export interface SearchResult {
  id: string
  path: string
  basename: string
  source_name: string
  source_id: string
  agent_status?: string | null
  type: string
  size_bytes: number
  modified_at: number // Unix timestamp
  snippet: string // Content with <mark> highlighting
  score: number // Relevance score
}

/**
 * Search response from API
 */
export interface SearchResponse {
  results: SearchResult[]
  total: number
  limit: number
  offset: number
  processing_time_ms: number
}

// ============================================================================
// App Settings Types
// ============================================================================

export interface AppSettings {
  unsupported_file_policy: 'skip' | 'metadata_only'
  media_metadata_mode: 'auto' | 'off'
  raw_metadata_mode: 'auto' | 'off'
  index_gps_metadata: boolean
  show_previews: boolean
  raw_preview_enabled: boolean
  max_preview_size_mb: 25 | 50 | 100
  media_probe_max_size_mb: number
  max_text_file_size_mb: number
  max_pdf_file_size_mb: number
  max_office_file_size_mb: number
  image_metadata_max_size_mb: number
  epub_extraction_max_size_mb: number
  comic_extraction_max_size_mb: number
  readable_preview_page_chars: number
  long_text_pagination_threshold_chars: number
  default_scan_schedule?: ScheduleConfig | null
  remote_agents_enabled: boolean
  audit_retention_days: number
}

export type AppSettingsUpdate = Partial<AppSettings>

// ============================================================================
// Status Types
// ============================================================================

/**
 * Failed file entry in status response
 */
export interface FailedFile {
  path: string
  error: string | null
}

/**
 * Per-source indexing status
 * Matches backend IndexingService.get_source_status() response
 */
export interface SourceStatus {
  source_id: string
  source_name: string
  total_files: number
  successful: number
  failed: number
  skipped: number
  last_indexed_at?: string | null // ISO datetime string
  scan_schedule?: string | null
  last_scan_at?: string | null
  next_scan_at?: string | null
  indexing?: boolean // a local scan or reindex is running for this source right now
  last_reindex_error?: { message: string; at: string } | null // cleared by the next reindex that works
  location_type?: 'local' | 'agent'
  failed_files: FailedFile[]
}

/**
 * Health check response from /api/health
 */
export interface HealthResponse {
  status: 'healthy' | 'degraded'
  service: string
  version: string
  setup_required: boolean
  meilisearch: {
    status: string
    [key: string]: unknown
  }
}

/**
 * Overall status response from /api/status
 * Note: API returns { sources: [...] }, not a bare array
 */
/**
 * Progress of an automatic search index rebuild, from /api/index-rebuild
 */
export interface IndexRebuildStatus {
  state: 'idle' | 'running' | 'waiting_for_agents'
  total_sources: number
  completed_sources: number
  waiting_sources: number
  started_at: string | null
}

/** A source a rebuild is holding until its agent is back online (admin Status page) */
export interface IndexUpgradeFailure {
  task_uid: number | null
  message: string
  action: string
}

export interface WaitingForAgentSource {
  source_id: string
  source_name: string
  agent_id: string | null
  agent_name: string | null
}

export interface StatusResponse {
  sources: SourceStatus[]
  legacy_mode?: boolean
  index_empty_without_rebuild?: boolean
  waiting_for_agents?: WaitingForAgentSource[]
  index_upgrade_failure?: IndexUpgradeFailure | null
}

// ============================================================================
// Reindex Types
// ============================================================================

/**
 * Reindex response from /api/sources/{id}/reindex (202). The work runs in the background,
 * so there are no final stats here.
 */
export interface ReindexResponse {
  message: string
  status: string
  full?: boolean
}

// ============================================================================
// Error Types
// ============================================================================

/**
 * API error response
 */
export interface APIError {
  detail: string
}

// ============================================================================
// Auth Types
// ============================================================================

/**
 * Auth status response from /api/auth/status
 */
export interface AuthStatusResponse {
  setup_required: boolean
}

/**
 * Request body for initial setup
 */
export interface SetupRequest {
  username: string
  password: string
}

/**
 * Request body for login
 */
export interface LoginRequest {
  username: string
  password: string
}

/**
 * Auth response with JWT token
 */
export interface AuthResponse {
  access_token: string
  token_type: string
  expires_in: number
}

/**
 * Request body for changing your own password
 */
export interface ChangePasswordRequest {
  current_password: string
  new_password: string
}

/**
 * An API token as its owner sees it. The secret is never included.
 */
export interface ApiToken {
  id: number
  name: string
  scope: 'search'
  display_prefix: string
  created_at: string
  expires_at: string | null
  last_used_at: string | null
  revoked: boolean
  revoked_at: string | null
  status: ApiTokenStatus
}

/**
 * Revoked wins over expired, the same as the server checks.
 */
export type ApiTokenStatus = 'active' | 'revoked' | 'expired'

/**
 * A newly created API token. `token` is the full secret and is only sent once.
 */
export interface ApiTokenCreated extends ApiToken {
  token: string
}

/**
 * Request body for creating an API token. null means it never expires.
 */
export interface CreateApiTokenRequest {
  name: string
  expires_in_days: 30 | 90 | 365 | null
}

export type UserRole = 'admin' | 'member'

/**
 * One audit log entry. actor_username is kept after the user is deleted; it is null for failed sign-ins.
 */
export interface AuditEvent {
  id: number
  created_at: string
  actor_user_id: number | null
  actor_username: string | null
  action: string
  target_type: string | null
  target_id: number | null
  target_label: string | null
  detail: Record<string, unknown> | null
  ip: string | null
}

/**
 * A page of audit entries, newest first. Pass next_before as `before` to get the next page.
 */
export interface AuditPage {
  events: AuditEvent[]
  next_before: number | null
}

/**
 * Filters for the audit log. Leave a field out to not filter on it.
 */
export interface AuditQuery {
  user?: string
  action?: string
  before?: number
  limit?: number
}

/**
 * A user as listed on the admin Users screen
 */
export interface AdminUser {
  id: number
  username: string
  role: UserRole
  is_active: boolean
  must_change_password: boolean
  created_at: string
  created_by: string | null
  last_login_at: string | null
}

/**
 * Request body for an admin creating a user
 */
export interface CreateUserRequest {
  username: string
  password: string
  role: UserRole
}

/**
 * Request body for an admin changing a user's role or active state
 */
export interface UpdateUserRequest {
  role?: UserRole
  is_active?: boolean
}

/**
 * Request body for an admin setting a temporary password
 */
export interface ResetUserPasswordRequest {
  password: string
}

/**
 * User info response from /api/auth/me
 */
export interface User {
  id: number
  username: string
  is_active: boolean
  created_at: string
  role: 'admin' | 'member'
  must_change_password: boolean
}

/**
 * Validation error (422)
 */
export interface ValidationError {
  detail: Array<{
    loc: (string | number)[]
    msg: string
    type: string
  }>
}

export interface SourceBatchSettings extends ScheduleConfig {
  include_patterns: string[]
  exclude_patterns: string[]
  use_default_schedule: boolean
  processing_mode: ProcessingMode | null
}
export interface SourceBatchCreate {
  id: string
  location_type: 'local' | 'agent'
  agent_id: string | null
  common_settings: SourceBatchSettings
  items: { id: string; name: string; root_path: string }[]
}
export interface SourceBatchItem {
  id: string
  name: string
  root_path: string
  state: 'pending' | 'created' | 'already_exists' | 'duplicate_selection' | 'failed'
  source_id: string | null
  source_deleted: boolean
  duplicate_of_item_id: string | null
  error: string | null
  updated_at: string
  warning?: string | null
}
export interface SourceBatch {
  id: string
  location_type: 'local' | 'agent'
  agent_id: string | null
  common_settings: SourceBatchSettings
  fingerprint: string
  dismissed: boolean
  created_at: string
  updated_at: string
  items: SourceBatchItem[]
}
export interface SourceBatchSummary {
  id: string
  created_at: string
  updated_at: string
  fingerprint: string
  dismissed: boolean
  state: 'pending' | 'needs_attention' | 'complete'
  counts: Record<SourceBatchItem['state'], number>
}
export interface SourceBatchPage { batches: SourceBatchSummary[]; next_cursor: string | null }
