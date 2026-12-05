import { act, fireEvent, render, screen, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import SourcesPage, { SourceForm } from './SourcesPage'
import { ApiError } from '@/lib/api'
import type { Source, SourceBatchPage } from '@/types/api'

const testPath = vi.fn()
let mutationPending = false
let mockSources: Source[] = []
let mockBatchPage: SourceBatchPage = { batches: [], next_cursor: null }
let mockStatusSources: { source_id: string; indexing?: boolean }[] | null = null
let localRootsState: { data: { browse_available: boolean; roots: { root_id: string; path: string; label: string }[] } | undefined; isLoading: boolean; isError: boolean; refetch: () => void } =
  { data: { browse_available: false, roots: [] }, isLoading: false, isError: false, refetch: vi.fn() }
const browseLocalDirectory = vi.fn()
const refetchSources = vi.fn()
const deleteMutate = vi.fn()
const reindexMutate = vi.fn()
let deferredBatchCreated: ((id: string) => void) | null = null
vi.mock('./BatchSourceDialog', () => ({
  BatchSourceDialog: ({ onClose, onSourceCreated }: { onClose: () => void; onSourceCreated: (id: string) => void }) => <div>
    <button onClick={() => onSourceCreated('qa-source')}>Simulate batch creation</button>
    <button onClick={() => { deferredBatchCreated = onSourceCreated }}>Capture creation callback</button>
    <button onClick={onClose}>Close batch</button>
  </div>,
}))
vi.mock('@/hooks/useApi', async () => {
  const actual = await vi.importActual<typeof import('@/hooks/useApi')>('@/hooks/useApi')
  return {
    ...actual,
    useTestSourcePath: () => ({ mutate: testPath, isPending: mutationPending }),
    useSources: () => ({ data: mockSources, isLoading: false, error: null, refetch: refetchSources }),
    useAppSettings: () => ({ data: undefined }),
    useAgents: () => ({ data: [] }),
    useSourceBatches: () => ({ data: mockBatchPage, isLoading: false, refetch: vi.fn() }),
    useCreateSource: () => ({ mutate: vi.fn(), reset: vi.fn(), isPending: false }),
    useUpdateSource: () => ({ mutate: vi.fn(), isPending: false }),
    useDeleteSource: () => ({ mutate: deleteMutate, isPending: false }),
    useReindexSource: () => ({ mutate: reindexMutate, isPending: false }),
    useStatus: () => ({ data: mockStatusSources ? { sources: mockStatusSources } : undefined }),
    useLocalSourceRoots: () => localRootsState,
  }
})
vi.mock('@/lib/api', async () => {
  const actual = await vi.importActual<typeof import('@/lib/api')>('@/lib/api')
  return {
    ...actual,
    browseLocalDirectory: (...args: unknown[]) => browseLocalDirectory(...args),
  }
})

const agent = { id: 'agent-1', name: 'Online agent', platform: 'linux', version: '1', protocol_version: 1, allowed_roots: [{ root_id: 'docs', path: '/srv/docs' }], default_processing_mode: 'on_agent' as const, auto_update: false, status: 'online' as const, approved_at: '2026-01-01T00:00:00Z', last_seen_at: null, disabled_at: null, created_at: '', updated_at: '', health: null, summary: { attached_sources: 0, indexed_documents: 0, pending_jobs: 0, active_jobs: 0, failed_jobs: 0, earliest_next_scan_at: null } }

describe('SourceForm remote source flow', () => {
  beforeEach(() => { testPath.mockReset(); mutationPending = false; localRootsState = { data: { browse_available: false, roots: [] }, isLoading: false, isError: false, refetch: vi.fn() }; browseLocalDirectory.mockReset() })
  it('shows a successful local test started from a blank path', () => {
    render(<SourceForm remoteAgentsEnabled agents={[]} defaultSchedule={null} onSubmit={vi.fn()} onCancel={vi.fn()} isLoading={false} />)
    fireEvent.change(screen.getByLabelText('Root Path'), { target: { value: '/data/documents' } })
    fireEvent.click(screen.getByRole('button', { name: 'Test' }))
    act(() => testPath.mock.calls[testPath.mock.calls.length - 1][1].onSuccess({ ok: true, message: 'Ready', path: '/data/documents', exists: true, is_directory: true, readable: true, inside_allowed_roots: true, allowed_roots: ['/data'], looks_like_host_path: false }))
    expect(screen.getByText('Ready')).toBeInTheDocument()
    expect(screen.getByRole('status')).toHaveTextContent('Ready')
  })

  it('announces local validation failure as an alert', () => {
    render(<SourceForm remoteAgentsEnabled agents={[]} defaultSchedule={null} onSubmit={vi.fn()} onCancel={vi.fn()} isLoading={false} />)
    fireEvent.change(screen.getByLabelText('Root Path'), { target: { value: '/data/missing' } })
    fireEvent.click(screen.getByRole('button', { name: 'Test' }))
    act(() => testPath.mock.calls[testPath.mock.calls.length - 1][1].onError(new Error('path unavailable')))
    expect(screen.getByRole('alert')).toHaveTextContent('path unavailable')
  })

  it('ignores a late local test error after its path changes', () => {
    render(<SourceForm remoteAgentsEnabled agents={[]} defaultSchedule={null} onSubmit={vi.fn()} onCancel={vi.fn()} isLoading={false} />)
    fireEvent.change(screen.getByLabelText('Root Path'), { target: { value: '/data/old' } })
    fireEvent.click(screen.getByRole('button', { name: 'Test' }))
    const oldRequest = testPath.mock.calls[testPath.mock.calls.length - 1][1]
    fireEvent.change(screen.getByLabelText('Root Path'), { target: { value: '/data/new' } })
    act(() => oldRequest.onError(new Error('old failure')))
    expect(screen.queryByText('old failure')).not.toBeInTheDocument()
  })

  it('ignores a late local test result after its path changes', () => {
    render(<SourceForm remoteAgentsEnabled agents={[]} defaultSchedule={null} onSubmit={vi.fn()} onCancel={vi.fn()} isLoading={false} />)
    fireEvent.change(screen.getByLabelText('Root Path'), { target: { value: '/data/old' } })
    fireEvent.click(screen.getByRole('button', { name: 'Test' }))
    const oldRequest = testPath.mock.calls[testPath.mock.calls.length - 1][1]
    fireEvent.change(screen.getByLabelText('Root Path'), { target: { value: '/data/new' } })
    act(() => oldRequest.onSuccess({ ok: true, message: 'old ready', path: '/data/old', exists: true, is_directory: true, readable: true, inside_allowed_roots: true, allowed_roots: ['/data'], looks_like_host_path: false }))
    expect(screen.queryByText('old ready')).not.toBeInTheDocument()
  })

  it('lets a new path test supersede a pending request and only accepts the newest result', () => {
    testPath.mockImplementation(() => { mutationPending = true })
    render(<SourceForm remoteAgentsEnabled agents={[]} defaultSchedule={null} onSubmit={vi.fn()} onCancel={vi.fn()} isLoading={false} />)
    fireEvent.change(screen.getByLabelText('Root Path'), { target: { value: '/data/a' } })
    fireEvent.click(screen.getByRole('button', { name: 'Test' }))
    const requestA = testPath.mock.calls[0][1]
    fireEvent.change(screen.getByLabelText('Root Path'), { target: { value: '/data/b' } })
    expect(screen.getByRole('button', { name: 'Test' })).toBeEnabled()
    fireEvent.click(screen.getByRole('button', { name: 'Test' }))
    const requestB = testPath.mock.calls[1][1]
    act(() => requestA.onSuccess({ ok: true, message: 'A ready', path: '/data/a', exists: true, is_directory: true, readable: true, inside_allowed_roots: true, allowed_roots: ['/data'], looks_like_host_path: false }))
    expect(screen.queryByText('A ready')).not.toBeInTheDocument()
    act(() => requestB.onSuccess({ ok: true, message: 'B ready', path: '/data/b', exists: true, is_directory: true, readable: true, inside_allowed_roots: true, allowed_roots: ['/data'], looks_like_host_path: false }))
    expect(screen.getByRole('status')).toHaveTextContent('B ready')
  })

  it('lets agent and location changes abandon a pending remote test', () => {
    testPath.mockImplementation(() => { mutationPending = true })
    render(<SourceForm remoteAgentsEnabled agents={[agent, { ...agent, id: 'agent-2', name: 'Other agent' }]} defaultSchedule={null} onSubmit={vi.fn()} onCancel={vi.fn()} isLoading={false} />)
    fireEvent.click(screen.getByLabelText('Remote agent'))
    fireEvent.change(screen.getByLabelText('Approved agent'), { target: { value: 'agent-1' } })
    fireEvent.change(screen.getByLabelText('Remote path'), { target: { value: '/srv/docs/a' } })
    fireEvent.click(screen.getByRole('button', { name: 'Test path' }))
    fireEvent.change(screen.getByLabelText('Approved agent'), { target: { value: 'agent-2' } })
    fireEvent.change(screen.getByLabelText('Remote path'), { target: { value: '/srv/docs/b' } })
    expect(screen.getByRole('button', { name: 'Test path' })).toBeEnabled()
    fireEvent.click(screen.getByLabelText('Local'))
    expect(screen.getByRole('button', { name: 'Test' })).toBeEnabled()
  })
  it('requires completed remote validation before saving a new path', () => {
    const submit = vi.fn()
    render(<SourceForm remoteAgentsEnabled agents={[agent]} defaultSchedule={null} onSubmit={submit} onCancel={vi.fn()} isLoading={false} />)
    fireEvent.click(screen.getByLabelText('Remote agent'))
    fireEvent.change(screen.getByLabelText('Approved agent'), { target: { value: 'agent-1' } })
    fireEvent.change(screen.getByLabelText('Allowed root'), { target: { value: '/srv/docs' } })
    fireEvent.change(screen.getByLabelText('Remote path'), { target: { value: '/srv/docs/team' } })
    fireEvent.click(screen.getByRole('button', { name: 'Test path' }))
    const callbacks = testPath.mock.calls[0][1]
    act(() => callbacks.onSuccess({ ok: false, status: 'pending', message: 'Queued', path: '/srv/docs/team', exists: false, is_directory: false, readable: false, inside_allowed_roots: true, allowed_roots: ['/srv/docs'], looks_like_host_path: false }))
    fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'Team docs' } })
    expect(screen.getByRole('button', { name: 'Add Source' })).toBeDisabled()
    act(() => callbacks.onSuccess({ ok: true, status: 'completed', job_id: 'validation-job', message: 'Ready', path: '/srv/docs/team', exists: true, is_directory: true, readable: true, inside_allowed_roots: true, allowed_roots: ['/srv/docs'], looks_like_host_path: false }))
    expect(screen.getByRole('button', { name: 'Add Source' })).not.toBeDisabled()
    fireEvent.click(screen.getByRole('button', { name: 'Add Source' }))
    expect(submit).toHaveBeenCalledWith(expect.objectContaining({ location_type: 'agent', agent_id: 'agent-1', root_path: '/srv/docs/team', processing_mode: null, path_validation_job_id: 'validation-job' }))
  })

  it('tests and saves the native path selected from a Windows agent root', () => {
    const submit = vi.fn()
    const windows = { ...agent, platform: 'win32-x64', allowed_roots: [{ root_id: 'docs', path: 'C:\\Data\\Docs' }] }
    render(<SourceForm remoteAgentsEnabled agents={[windows]} defaultSchedule={null} onSubmit={submit} onCancel={vi.fn()} isLoading={false} />)
    fireEvent.click(screen.getByLabelText('Remote agent'))
    fireEvent.change(screen.getByLabelText('Approved agent'), { target: { value: 'agent-1' } })
    fireEvent.change(screen.getByLabelText('Allowed root'), { target: { value: 'docs' } })
    fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'Windows docs' } })
    fireEvent.click(screen.getByRole('button', { name: 'Test path' }))
    expect(testPath).toHaveBeenLastCalledWith(expect.objectContaining({ root_path: 'C:\\Data\\Docs' }), expect.anything())
    act(() => testPath.mock.calls[testPath.mock.calls.length - 1][1].onSuccess({ ok: true, status: 'completed', job_id: 'windows-validation', message: 'Ready', path: 'C:\\Data\\Docs', exists: true, is_directory: true, readable: true, inside_allowed_roots: true, allowed_roots: ['C:\\Data\\Docs'], looks_like_host_path: false }))
    fireEvent.click(screen.getByRole('button', { name: 'Add Source' }))
    expect(submit).toHaveBeenCalledWith(expect.objectContaining({ root_path: 'C:\\Data\\Docs', path_validation_job_id: 'windows-validation' }))
  })

  it('hides remote location controls while the feature is disabled', () => {
    render(<SourceForm remoteAgentsEnabled={false} agents={[agent]} defaultSchedule={null} onSubmit={vi.fn()} onCancel={vi.fn()} isLoading={false} />)
    expect(screen.queryByLabelText('Remote agent')).not.toBeInTheDocument()
    expect(screen.getByLabelText('Root Path')).toBeInTheDocument()
  })

  it('shows the offline response from remote validation', () => {
    render(<SourceForm remoteAgentsEnabled agents={[agent]} defaultSchedule={null} onSubmit={vi.fn()} onCancel={vi.fn()} isLoading={false} />)
    fireEvent.click(screen.getByLabelText('Remote agent'))
    fireEvent.change(screen.getByLabelText('Approved agent'), { target: { value: 'agent-1' } })
    fireEvent.change(screen.getByLabelText('Remote path'), { target: { value: '/srv/docs' } })
    fireEvent.click(screen.getByRole('button', { name: 'Test path' }))
    act(() => testPath.mock.calls[testPath.mock.calls.length - 1][1].onError(new ApiError('agent_offline', 409, 'agent_offline')))
    expect(screen.getByText('agent_offline')).toBeInTheDocument()
  })

  it('allows a degraded connected agent to be selected and tested', () => {
    const degraded = { ...agent, status: 'degraded' as const, health: { code: 'recent_indexing_failures' as const, affected_sources: 1, truncated: false, observed_at: '2026-01-01T00:00:00Z' } }
    render(<SourceForm remoteAgentsEnabled agents={[degraded]} defaultSchedule={null} onSubmit={vi.fn()} onCancel={vi.fn()} isLoading={false} />)

    fireEvent.click(screen.getByLabelText('Remote agent'))
    fireEvent.change(screen.getByLabelText('Approved agent'), { target: { value: 'agent-1' } })
    fireEvent.change(screen.getByLabelText('Remote path'), { target: { value: '/srv/docs' } })

    expect(screen.getByRole('button', { name: 'Test path' })).toBeEnabled()
  })

  it('shows the backend allowed-root validation message', () => {
    render(<SourceForm remoteAgentsEnabled agents={[agent]} defaultSchedule={null} onSubmit={vi.fn()} onCancel={vi.fn()} isLoading={false} />)
    fireEvent.click(screen.getByLabelText('Remote agent'))
    fireEvent.change(screen.getByLabelText('Approved agent'), { target: { value: 'agent-1' } })
    fireEvent.change(screen.getByLabelText('Remote path'), { target: { value: '/outside' } })
    fireEvent.click(screen.getByRole('button', { name: 'Test path' }))
    act(() => testPath.mock.calls[testPath.mock.calls.length - 1][1].onError(new ApiError('path is outside allowed roots', 422, 'path is outside allowed roots')))
    expect(screen.getByText('path is outside allowed roots')).toBeInTheDocument()
  })

  it('keeps global scheduling and agent ownership when a remote source follows the default', () => {
    const submit = vi.fn()
    render(<SourceForm remoteAgentsEnabled agents={[agent]} defaultSchedule={{ schedule_type: 'cron', scan_schedule: '@daily' }} onSubmit={submit} onCancel={vi.fn()} isLoading={false} />)
    fireEvent.click(screen.getByLabelText('Remote agent'))
    fireEvent.change(screen.getByLabelText('Approved agent'), { target: { value: 'agent-1' } })
    fireEvent.change(screen.getByLabelText('Remote path'), { target: { value: '/srv/docs' } })
    fireEvent.click(screen.getByRole('button', { name: 'Test path' }))
    testPath.mock.calls[testPath.mock.calls.length - 1][1].onSuccess({ ok: true, status: 'completed', job_id: 'default-validation-job', message: 'Ready', path: '/srv/docs', exists: true, is_directory: true, readable: true, inside_allowed_roots: true, allowed_roots: ['/srv/docs'], looks_like_host_path: false })
    fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'Remote docs' } })
    expect(screen.getByLabelText('Use global default')).toBeInTheDocument()
    fireEvent.click(screen.getByLabelText('Use global default'))
    fireEvent.click(screen.getByRole('button', { name: 'Add Source' }))
    expect(submit).toHaveBeenCalledWith(expect.objectContaining({ agent_id: 'agent-1', location_type: 'agent', path_validation_job_id: 'default-validation-job', use_default_schedule: true, schedule_type: 'cron', scan_schedule: null }))
  })

  it('supports a processing override and returning to inherited mode', () => {
    const submit = vi.fn()
    const source = { id: 'remote-source', name: 'Remote docs', root_path: '/srv/docs', location_type: 'agent' as const, agent_id: 'agent-1', processing_mode: null, created_at: '', updated_at: '' }
    const view = render(<SourceForm source={source} remoteAgentsEnabled agents={[agent]} defaultSchedule={null} onSubmit={submit} onCancel={vi.fn()} isLoading={false} />)
    fireEvent.change(screen.getByLabelText('Processing mode'), { target: { value: 'on_server' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }))
    expect(submit).toHaveBeenLastCalledWith(expect.objectContaining({ processing_mode: 'on_server', agent_id: 'agent-1', root_path: '/srv/docs' }))
    view.unmount(); submit.mockClear()
    render(<SourceForm source={{ ...source, processing_mode: 'on_server' }} remoteAgentsEnabled agents={[agent]} defaultSchedule={null} onSubmit={submit} onCancel={vi.fn()} isLoading={false} />)
    fireEvent.change(screen.getByLabelText('Processing mode'), { target: { value: '' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }))
    expect(submit).toHaveBeenLastCalledWith(expect.objectContaining({ processing_mode: null, agent_id: 'agent-1', root_path: '/srv/docs' }))
  })

  it('sends a fresh completed validation proof when editing a remote path', () => {
    const submit = vi.fn()
    const source = { id: 'remote-source', name: 'Remote docs', root_path: '/srv/docs', location_type: 'agent' as const, agent_id: 'agent-1', processing_mode: null, created_at: '', updated_at: '' }
    render(<SourceForm source={source} remoteAgentsEnabled agents={[agent]} defaultSchedule={null} onSubmit={submit} onCancel={vi.fn()} isLoading={false} />)
    fireEvent.change(screen.getByLabelText('Remote path'), { target: { value: '/srv/docs/new' } })
    fireEvent.click(screen.getByRole('button', { name: 'Test path' }))
    act(() => testPath.mock.calls[testPath.mock.calls.length - 1][1].onSuccess({ ok: true, status: 'completed', job_id: 'update-validation', message: 'Ready', path: '/srv/docs/new', exists: true, is_directory: true, readable: true, inside_allowed_roots: true, allowed_roots: ['/srv/docs'], looks_like_host_path: false }))

    fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }))

    expect(submit).toHaveBeenCalledWith(expect.objectContaining({ root_path: '/srv/docs/new', path_validation_job_id: 'update-validation' }))
  })

  it('ignores a late validation result after the remote path changes', () => {
    render(<SourceForm remoteAgentsEnabled agents={[agent]} defaultSchedule={null} onSubmit={vi.fn()} onCancel={vi.fn()} isLoading={false} />)
    fireEvent.click(screen.getByLabelText('Remote agent'))
    fireEvent.change(screen.getByLabelText('Approved agent'), { target: { value: 'agent-1' } })
    fireEvent.change(screen.getByLabelText('Remote path'), { target: { value: '/srv/docs/old' } })
    fireEvent.click(screen.getByRole('button', { name: 'Test path' }))
    const oldRequest = testPath.mock.calls[testPath.mock.calls.length - 1][1]
    fireEvent.change(screen.getByLabelText('Remote path'), { target: { value: '/srv/docs/new' } })
    fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'Remote docs' } })

    oldRequest.onSuccess({ ok: true, status: 'completed', job_id: 'old-validation', message: 'Ready', path: '/srv/docs/old', exists: true, is_directory: true, readable: true, inside_allowed_roots: true, allowed_roots: ['/srv/docs'], looks_like_host_path: false })

    expect(screen.getByRole('button', { name: 'Add Source' })).toBeDisabled()
  })

  it('does not authorize create from pending or failed validation responses', () => {
    render(<SourceForm remoteAgentsEnabled agents={[agent]} defaultSchedule={null} onSubmit={vi.fn()} onCancel={vi.fn()} isLoading={false} />)
    fireEvent.click(screen.getByLabelText('Remote agent'))
    fireEvent.change(screen.getByLabelText('Approved agent'), { target: { value: 'agent-1' } })
    fireEvent.change(screen.getByLabelText('Remote path'), { target: { value: '/srv/docs/team' } })
    fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'Team docs' } })
    fireEvent.click(screen.getByRole('button', { name: 'Test path' }))
    const callbacks = testPath.mock.calls[testPath.mock.calls.length - 1][1]
    act(() => callbacks.onSuccess({ ok: false, status: 'pending', job_id: 'pending', message: 'Queued', path: '/srv/docs/team', exists: false, is_directory: false, readable: false, inside_allowed_roots: true, allowed_roots: ['/srv/docs'], looks_like_host_path: false }))
    expect(screen.getByRole('button', { name: 'Add Source' })).toBeDisabled()
    act(() => callbacks.onSuccess({ ok: false, status: 'failed', job_id: 'failed', message: 'Failed', path: '/srv/docs/team', exists: false, is_directory: false, readable: false, inside_allowed_roots: true, allowed_roots: ['/srv/docs'], looks_like_host_path: false }))
    expect(screen.getByRole('button', { name: 'Add Source' })).toBeDisabled()
  })

  it('invalidates completed validation when the remote agent or location changes', () => {
    const secondAgent = { ...agent, id: 'agent-2', name: 'Other agent' }
    render(<SourceForm remoteAgentsEnabled agents={[agent, secondAgent]} defaultSchedule={null} onSubmit={vi.fn()} onCancel={vi.fn()} isLoading={false} />)
    fireEvent.click(screen.getByLabelText('Remote agent'))
    fireEvent.change(screen.getByLabelText('Approved agent'), { target: { value: 'agent-1' } })
    fireEvent.change(screen.getByLabelText('Remote path'), { target: { value: '/srv/docs/team' } })
    fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'Team docs' } })
    fireEvent.click(screen.getByRole('button', { name: 'Test path' }))
    act(() => testPath.mock.calls[testPath.mock.calls.length - 1][1].onSuccess({ ok: true, status: 'completed', job_id: 'validation-job', message: 'Ready', path: '/srv/docs/team', exists: true, is_directory: true, readable: true, inside_allowed_roots: true, allowed_roots: ['/srv/docs'], looks_like_host_path: false }))
    expect(screen.getByRole('button', { name: 'Add Source' })).not.toBeDisabled()

    fireEvent.change(screen.getByLabelText('Approved agent'), { target: { value: 'agent-2' } })
    fireEvent.change(screen.getByLabelText('Remote path'), { target: { value: '/srv/docs/team' } })
    expect(screen.getByRole('button', { name: 'Add Source' })).toBeDisabled()
    fireEvent.click(screen.getByLabelText('Local'))
    fireEvent.click(screen.getByLabelText('Remote agent'))
    fireEvent.change(screen.getByLabelText('Remote path'), { target: { value: '/srv/docs/team' } })
    expect(screen.getByRole('button', { name: 'Add Source' })).toBeDisabled()
  })

  it('keeps an unchanged existing remote source editable while its agent is offline', () => {
    const submit = vi.fn()
    const offlineAgent = { ...agent, status: 'offline' as const }
    const source = { id: 'remote-source', name: 'Remote docs', root_path: '/srv/docs', location_type: 'agent' as const, agent_id: 'agent-1', processing_mode: null, created_at: '', updated_at: '' }
    render(<SourceForm source={source} remoteAgentsEnabled agents={[offlineAgent]} defaultSchedule={null} onSubmit={submit} onCancel={vi.fn()} isLoading={false} />)
    fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'Renamed docs' } })

    expect(screen.getByRole('button', { name: 'Save Changes' })).not.toBeDisabled()
    fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }))
    expect(submit).toHaveBeenCalledWith(expect.objectContaining({ name: 'Renamed docs', root_path: '/srv/docs' }))
  })

  it('blocks saving an existing remote source whose agent was revoked until a new one is chosen', () => {
    const submit = vi.fn()
    const revokedAgent = { ...agent, status: 'revoked' as const }
    const onlineAgent = { ...agent, id: 'agent-2', name: 'Backup agent' }
    const source = { id: 'remote-source', name: 'Remote docs', root_path: '/srv/docs', location_type: 'agent' as const, agent_id: 'agent-1', processing_mode: null, created_at: '', updated_at: '' }
    render(<SourceForm source={source} remoteAgentsEnabled agents={[revokedAgent, onlineAgent]} defaultSchedule={null} onSubmit={submit} onCancel={vi.fn()} isLoading={false} />)

    expect(screen.getByLabelText('Approved agent')).toHaveValue('')
    expect(screen.getByText(/Select an approved agent before saving/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Save Changes' })).toBeDisabled()

    fireEvent.change(screen.getByLabelText('Approved agent'), { target: { value: 'agent-2' } })
    expect(screen.queryByText(/Select an approved agent before saving/)).not.toBeInTheDocument()
    fireEvent.change(screen.getByLabelText('Remote path'), { target: { value: '/srv/docs' } })
    fireEvent.click(screen.getByRole('button', { name: 'Test path' }))
    act(() => testPath.mock.calls[testPath.mock.calls.length - 1][1].onSuccess({ ok: true, status: 'completed', job_id: 'revoked-agent-validation', message: 'Ready', path: '/srv/docs', exists: true, is_directory: true, readable: true, inside_allowed_roots: true, allowed_roots: ['/srv/docs'], looks_like_host_path: false }))
    expect(screen.getByRole('button', { name: 'Save Changes' })).not.toBeDisabled()
    fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }))
    expect(submit).toHaveBeenCalledWith(expect.objectContaining({ agent_id: 'agent-2' }))
  })

  it('does not apply the agent-selection guard to a local source', () => {
    const source = { id: 'local-source', name: 'Local docs', root_path: '/data/docs', location_type: 'local' as const, agent_id: null, processing_mode: null, created_at: '', updated_at: '' }
    render(<SourceForm source={source} remoteAgentsEnabled agents={[{ ...agent, status: 'revoked' as const }]} defaultSchedule={null} onSubmit={vi.fn()} onCancel={vi.fn()} isLoading={false} />)
    expect(screen.queryByText(/Select an approved agent before saving/)).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Save Changes' })).not.toBeDisabled()
  })

  it('preserves a disabled remote binding while submitting a maintenance-only edit', () => {
    const submit = vi.fn()
    render(<SourceForm source={{ id: 'remote-source', name: 'Remote docs', root_path: '/srv/docs', location_type: 'agent', agent_id: 'agent-1', processing_mode: null, created_at: '', updated_at: '' }} remoteAgentsEnabled={false} agents={[agent]} defaultSchedule={null} onSubmit={submit} onCancel={vi.fn()} isLoading={false} />)
    expect(screen.getByText(/Remote source binding is unavailable while remote agents are disabled/)).toBeInTheDocument()
    fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'Renamed remote docs' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }))
    expect(submit).toHaveBeenCalledWith(expect.objectContaining({ name: 'Renamed remote docs' }))
    expect(submit.mock.calls[0][0]).not.toHaveProperty('location_type')
    expect(submit.mock.calls[0][0]).not.toHaveProperty('agent_id')
    expect(submit.mock.calls[0][0]).not.toHaveProperty('root_path')
    expect(submit.mock.calls[0][0]).not.toHaveProperty('processing_mode')
  })
})

describe('SourceForm local folder picker', () => {
  beforeEach(() => { testPath.mockReset(); mutationPending = false; localRootsState = { data: { browse_available: false, roots: [] }, isLoading: false, isError: false, refetch: vi.fn() }; browseLocalDirectory.mockReset() })

  it('picks a folder and fills Root Path, then resets when typed over', async () => {
    localRootsState.data = { browse_available: true, roots: [{ root_id: 'local-abc', path: '/data', label: '/data' }] }
    browseLocalDirectory.mockResolvedValueOnce({ root_id: 'local-abc', path: '', entries: [{ name: 'photos', path: 'photos' }], truncated: false })
    browseLocalDirectory.mockResolvedValueOnce({ root_id: 'local-abc', path: 'photos', entries: [], truncated: false })
    render(<SourceForm remoteAgentsEnabled={false} agents={[]} defaultSchedule={null} onSubmit={vi.fn()} onCancel={vi.fn()} isLoading={false} />)

    fireEvent.change(screen.getByLabelText('Allowed root'), { target: { value: 'local-abc' } })
    fireEvent.click(await screen.findByRole('button', { name: 'Open folder photos' }))
    expect(screen.getByLabelText('Root Path')).toHaveValue('/data/photos')

    fireEvent.change(screen.getByLabelText('Root Path'), { target: { value: '/data/typed' } })
    expect(screen.queryByRole('button', { name: 'Open folder photos' })).not.toBeInTheDocument()
  })

  it('keeps test and save actions usable after selecting from a truncated folder list while editing', async () => {
    const submit = vi.fn()
    const entries = Array.from({ length: 500 }, (_, index) => {
      const name = `folder-${String(index + 1).padStart(3, '0')}`
      return { name, path: name }
    })
    localRootsState.data = { browse_available: true, roots: [{ root_id: 'local-abc', path: '/data', label: '/data' }] }
    browseLocalDirectory.mockResolvedValueOnce({ root_id: 'local-abc', path: '', entries, truncated: true })
    browseLocalDirectory.mockResolvedValueOnce({ root_id: 'local-abc', path: 'folder-500', entries: [], truncated: false })
    render(<SourceForm source={{ id: 'local-source', name: 'Local docs', root_path: '/data/old', location_type: 'local', agent_id: null, processing_mode: null, created_at: '', updated_at: '' }} remoteAgentsEnabled={false} agents={[]} defaultSchedule={null} onSubmit={submit} onCancel={vi.fn()} isLoading={false} />)

    fireEvent.change(screen.getByLabelText('Allowed root'), { target: { value: 'local-abc' } })
    fireEvent.click(await screen.findByRole('button', { name: 'Open folder folder-500' }))
    expect(screen.getByLabelText('Root Path')).toHaveValue('/data/folder-500')

    fireEvent.click(screen.getByRole('button', { name: 'Test' }))
    expect(testPath).toHaveBeenLastCalledWith(expect.objectContaining({ root_path: '/data/folder-500' }), expect.anything())
    act(() => testPath.mock.calls[testPath.mock.calls.length - 1][1].onSuccess({ ok: true, message: 'Ready', path: '/data/folder-500', exists: true, is_directory: true, readable: true, inside_allowed_roots: true, allowed_roots: ['/data'], looks_like_host_path: false }))
    fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }))
    expect(submit).toHaveBeenCalledWith(expect.objectContaining({ root_path: '/data/folder-500' }))
  })
})

describe('SourcesPage list', () => {
  beforeEach(() => { mockSources = []; mockBatchPage = { batches: [], next_cursor: null }; refetchSources.mockReset(); deferredBatchCreated = null })

  it('refetches Sources once when a new batch creates a source and the dialog closes', () => {
    render(<SourcesPage />)
    fireEvent.click(screen.getByRole('button', { name: 'Add folders as sources' }))
    fireEvent.click(screen.getByRole('button', { name: 'Close batch' }))
    expect(refetchSources).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: 'Add folders as sources' }))
    fireEvent.click(screen.getByRole('button', { name: 'Simulate batch creation' }))
    fireEvent.click(screen.getByRole('button', { name: 'Close batch' }))
    expect(refetchSources).toHaveBeenCalledTimes(1)
    fireEvent.click(screen.getByRole('button', { name: 'Add folders as sources' }))
    fireEvent.click(screen.getByRole('button', { name: 'Close batch' }))
    expect(refetchSources).toHaveBeenCalledTimes(1)
  })

  it('flushes created Sources when the dialog X closes and ignores duplicate notifications', () => {
    render(<SourcesPage />)
    fireEvent.click(screen.getByRole('button', { name: 'Add folders as sources' }))
    fireEvent.click(screen.getByRole('button', { name: 'Simulate batch creation' }))
    fireEvent.click(screen.getByRole('button', { name: 'Simulate batch creation' }))
    expect(refetchSources).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: /^Close$/ }))
    expect(refetchSources).toHaveBeenCalledTimes(1)
  })

  it('refreshes immediately for a late result from a closed dialog even when another is open', () => {
    render(<SourcesPage />)
    fireEvent.click(screen.getByRole('button', { name: 'Add folders as sources' }))
    fireEvent.click(screen.getByRole('button', { name: 'Capture creation callback' }))
    fireEvent.click(screen.getByRole('button', { name: 'Close batch' }))
    fireEvent.click(screen.getByRole('button', { name: 'Add folders as sources' }))
    act(() => deferredBatchCreated?.('late-source'))
    expect(refetchSources).toHaveBeenCalledTimes(1)
    fireEvent.click(screen.getByRole('button', { name: 'Close batch' }))
    expect(refetchSources).toHaveBeenCalledTimes(1)
  })

  it('shows an agent offline badge for a source whose agent is unavailable', async () => {
    mockSources = [{
      id: 'remote-source',
      name: 'Remote docs',
      root_path: '/srv/docs',
      location_type: 'agent',
      agent_id: 'agent-1',
      agent_status: 'offline',
      processing_mode: null,
      created_at: '',
      updated_at: '',
    }]
    render(<SourcesPage />)
    expect(await screen.findByText('Agent offline')).toBeInTheDocument()
    expect(document.getElementById('source-remote-source')).toBeInTheDocument()
  })

  it('allows paging past a fully dismissed first page to recover older batches', () => {
    mockBatchPage = { batches: Array.from({ length: 20 }, (_, index) => ({
      id: `dismissed-${index}`, created_at: '', updated_at: '', fingerprint: '', dismissed: true,
      state: 'complete' as const, counts: { pending: 0, created: 1, already_exists: 0, duplicate_selection: 0, failed: 0 },
    })), next_cursor: 'older-page' }
    render(<SourcesPage />)
    expect(screen.getByRole('button', { name: 'More batches' })).toBeInTheDocument()
  })
})

describe('SourcesPage action errors', () => {
  const remoteSource = {
    id: 'remote-source',
    name: 'Remote docs',
    root_path: '/srv/docs',
    location_type: 'agent',
    agent_id: 'agent-1',
    agent_status: 'online',
    processing_mode: null,
    created_at: '',
    updated_at: '',
  } as Source

  beforeEach(() => {
    mockSources = [remoteSource]
    mockBatchPage = { batches: [], next_cursor: null }
    deleteMutate.mockReset()
    reindexMutate.mockReset()
  })

  it('explains a refused agent reindex in plain words', () => {
    render(<SourcesPage />)
    fireEvent.click(screen.getByRole('button', { name: 'Reindex Remote docs' }))
    act(() => reindexMutate.mock.calls[0][1].onError(new ApiError('agent_unavailable', 409, 'agent_unavailable')))
    expect(screen.getByRole('alert')).toHaveTextContent('The agent is offline. Try again once it reconnects.')
  })

  it('keeps the full reindex dialog open and shows why it failed', () => {
    render(<SourcesPage />)
    fireEvent.click(screen.getByRole('button', { name: 'Full reindex Remote docs' }))
    fireEvent.click(screen.getByRole('button', { name: 'Full reindex' }))
    act(() => reindexMutate.mock.calls[0][1].onError(new ApiError('remote_agents_disabled', 409, 'remote_agents_disabled')))
    expect(screen.getByText('Full reindex source?')).toBeInTheDocument()
    expect(within(screen.getByRole('dialog')).getByText('Remote agents are turned off. Turn them on to reindex this source.')).toBeInTheDocument()
  })

  it('keeps the delete dialog open and shows the API message', () => {
    render(<SourcesPage />)
    fireEvent.click(screen.getByRole('button', { name: 'Delete Remote docs' }))
    fireEvent.click(screen.getByRole('button', { name: 'Delete' }))
    const message = 'Failed to remove source data; try again.'
    act(() => deleteMutate.mock.calls[0][1].onError(new ApiError(message, 502, message)))
    expect(screen.getByText('Delete Source')).toBeInTheDocument()
    expect(screen.getByRole('alert')).toHaveTextContent(message)
  })
})

describe('SourcesPage reindex runs in the background', () => {
  const localSource = {
    id: 'docs',
    name: 'Docs',
    root_path: '/data/docs',
    location_type: 'local',
    created_at: '',
    updated_at: '',
  } as Source

  beforeEach(() => {
    mockSources = [localSource]
    mockStatusSources = null
    reindexMutate.mockReset()
  })

  it('closes the full reindex dialog on a 202 and says it started', () => {
    render(<SourcesPage />)
    fireEvent.click(screen.getByRole('button', { name: 'Full reindex Docs' }))
    fireEvent.click(screen.getByRole('button', { name: 'Full reindex' }))
    act(() => reindexMutate.mock.calls[0][1].onSuccess({ message: "Reindex started for source 'docs'", status: 'running', full: true }))

    expect(screen.queryByText('Full reindex source?')).not.toBeInTheDocument()
    expect(screen.getByText('Reindex started for Docs. Progress shows on the Status page.')).toBeInTheDocument()
  })

  it('says it started after a plain reindex too', () => {
    render(<SourcesPage />)
    fireEvent.click(screen.getByRole('button', { name: 'Reindex Docs' }))
    act(() => reindexMutate.mock.calls[0][1].onSuccess({ message: "Reindex started for source 'docs'", status: 'running', full: false }))

    expect(screen.getByText('Reindex started for Docs. Progress shows on the Status page.')).toBeInTheDocument()
  })

  it('keeps the full reindex dialog open with the message when the source is already indexing', () => {
    render(<SourcesPage />)
    fireEvent.click(screen.getByRole('button', { name: 'Full reindex Docs' }))
    fireEvent.click(screen.getByRole('button', { name: 'Full reindex' }))
    act(() => reindexMutate.mock.calls[0][1].onError(new ApiError("Indexing already in progress for source 'docs'", 409, undefined)))

    expect(screen.getByText('Full reindex source?')).toBeInTheDocument()
    expect(within(screen.getByRole('dialog')).getByText("Indexing already in progress for source 'docs'")).toBeInTheDocument()
  })

  it('spins the reindex button while the server reports the source as indexing', () => {
    mockStatusSources = [{ source_id: 'docs', indexing: true }]
    render(<SourcesPage />)

    expect(screen.getByRole('button', { name: 'Reindex Docs' })).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Reindex Docs' }).querySelector('.animate-spin')).not.toBeNull()
  })
})
