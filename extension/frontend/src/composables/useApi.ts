/**
 * API composables for fetching data from the DORIS backend.
 *
 * Backend API base: /api/v1
 * See backend OpenAPI spec at /openapi.json for full endpoint docs.
 */
import { ref, readonly, computed, onMounted } from 'vue'
import { enqueueDownload, enqueueBulkDownload } from './useDownloads'

const API_BASE = '/api/v1'

// ── Types matching backend Pydantic models ──────────────────────────

export interface SystemStatus {
  connected: boolean
  battery_level: number
  battery_voltage: number
  battery_time_remaining: string
  storage_used_percent: number
  storage_used_gb: number
  storage_total_gb: number
  cpu_usage: number
  memory_usage: number
  temperature: number | null
  uptime: string
}

export interface BatteryInfo {
  level: number
  voltage: number | null
  current: number | null
  temperature: number | null
  time_remaining: string
  charging: boolean
}

export interface StorageInfo {
  total_gb: number
  used_gb: number
  available_gb: number
  used_percent: number
  storage_type?: string
  /** Where a new recording would be written. */
  recording_target?: 'usb' | 'internal'
}

export interface SafeSurfaceStatus {
  ready: boolean
  blockers: string[]
  warnings: string[]
  navigator_release_available: boolean
  agt_release_available: boolean
  firmware: {
    version: string | null
    min_required: string
    compatible: boolean | null
    known: boolean
  }
  protocol: {
    capabilities: number | null
    capabilities_compatible: boolean
    compatible: boolean
    release_capability_ok: boolean
    agt_release_path_ok: boolean
    release_request_known: boolean
    release_request_stale: boolean
    release_actual_known: boolean
    release_actual_stale: boolean
    release_requested: boolean | null
    release_actual: boolean | null
    release_mismatch: boolean
    agt_status_stale: boolean
    shutdown_enabled: boolean
    bench_mode: boolean
    power_shutdown_requested: boolean
    shutdown_state: string
  }
  frame: {
    applied: boolean
    release: Record<string, unknown>
    critical_mismatches: Record<string, unknown>
    warnings: string[]
  }
}

export interface BatteryCapacityOption {
  capacity_mah: number
  label: string
}

export interface BatteryCapacityStatus {
  capacity_mah: number | null
  known: boolean
  options: BatteryCapacityOption[]
}

export interface LocationInfo {
  latitude: number
  longitude: number
  altitude: number
  depth: number
  heading: number
  speed: number
  satellites: number
  fix_type: string
  last_update: string
}

export interface SensorModule {
  id: string
  name: string
  type: string
  status: 'connected' | 'disconnected' | 'error'
  module_status: string
  last_reading: string | null
  power_usage: number
  sample_rate: number | null
  firmware_version: string | null
}

export interface SensorReading {
  sensor_id: string
  sensor_name: string
  value: number
  unit: string
  timestamp: string
  quality: number
}

export interface WifiNetwork {
  ssid: string
  signal_strength: number
  security: string
  frequency: string
  is_saved: boolean
  is_connected: boolean
}

export interface ConnectionStatus {
  is_connected: boolean
  ssid: string | null
  ip_address: string | null
  mac_address: string | null
  signal_strength: number | null
}

export interface NetworkInterface {
  name: string
  mac: string | null
  ip_addresses: string[]
  is_up: boolean
  role: 'hotspot' | 'wifi' | 'ethernet' | 'usb' | 'other' | null
}

export interface NetworkFullInfo {
  connection: ConnectionStatus
  available_networks: WifiNetwork[]
  is_scanning: boolean
  serial_number: string | null
  hotspot_ssid: string | null
  interfaces: NetworkInterface[]
}

/**
 * AP <-> STA mode switching state for the external WiFi radio.
 *
 * The external radio (`uap0`) runs *either* the DORIS hotspot *or* a
 * client connection to a local WLAN, never both at once. The user
 * triggers the switch from the Network Setup tab; ``mode`` reflects
 * the DORIS-side intent and is always force-reset to ``ap`` on every
 * backend startup so a power cycle reliably restores the hotspot.
 */
export interface WlanLastAttempt {
  ssid: string
  status: 'success' | 'failed'
  error: string | null
  timestamp: string
}

export interface WlanState {
  mode: 'ap' | 'sta_pending' | 'sta_connected'
  target_ssid: string | null
  ip_address: string | null
  last_attempt: WlanLastAttempt | null
}

export interface MissionSummary {
  id: string
  name: string
  status: string
  date: string
  duration: string
  location: string | null
  max_depth: number | null
  image_count: number
  video_count: number
}

/**
 * Post-dive processing lifecycle for one dive record.
 *
 * `null` on dives recorded before processing became an operator-triggered
 * step — those have never been offered to the job runner.
 */
export type DiveProcessingState = 'pending' | 'running' | 'complete' | 'failed'

/** Persisted dive records from GET /dive/history (dives/dive_*.json). */
export interface DiveHistorySummary {
  id: string
  name: string
  status: string
  date: string
  duration: string
  /** Start fix (kept for back-compat); prefer start_location/end_location. */
  location: string | null
  start_location: string | null
  end_location: string | null
  /** Shown in UI: log-derived when available, else user estimate. */
  max_depth: number | null
  estimated_depth_m: number | null
  log_max_depth_m: number | null
  mcap_relative_path: string | null
  image_count: number
  video_count: number
  configuration?: string
  processing_state: DiveProcessingState | null
  processing_finished_at: string | null
  processing_error: string | null
}

export interface MissionConfig {
  name: string
  start_trigger: {
    trigger_type: string
    value?: number | null
    scheduled_time?: string | null
    unit?: string | null
  }
  end_trigger: {
    trigger_type: string
    value?: number | null
    scheduled_time?: string | null
    unit?: string | null
  }
  timelapse_enabled: boolean
  timelapse_interval: number
  camera_settings: {
    resolution: string
    frame_rate: number
    focus: string
  }
  lighting_brightness: number
  sensors_enabled: string[]
}

export interface Mission {
  id: string
  name: string
  status: string
  config: MissionConfig
  created_at: string
  started_at: string | null
  completed_at: string | null
  duration_seconds: number | null
  location: string | null
  max_depth: number | null
  image_count: number
  video_count: number
}

export interface MediaFile {
  id: string
  filename: string
  media_type: 'image' | 'video' | 'data' | 'system'
  size_bytes: number
  duration_seconds: number | null
  resolution: string | null
  created_at: string
  mission_id: string | null
  /** Resolved dive label from dives/*.json or user folder name; null for system paths */
  dive_name?: string | null
  thumbnail_url: string | null
  download_url: string
  is_synced: boolean
  storage_locations: readonly ('internal' | 'external')[]
  backing_ids: readonly string[]
}

export interface MediaMission {
  mission_id: string
  mission_name: string
  date: string
  image_count: number
  video_count: number
  data_file_count: number
  total_size_bytes: number
  thumbnail_url: string | null
}

export interface SyncStatus {
  is_syncing: boolean
  pending_files: number
  synced_files: number
  total_files: number
  last_sync: string | null
  error: string | null
}

// ── Configuration types ─────────────────────────────────────────────

export interface TimeValue {
  number: string
  unit: 'seconds' | 'minutes' | 'hours'
}

export interface CameraSettings {
  enabled: boolean
  camera_type: 'continuous-video' | 'timelapse' | 'video-interval'
  capture_frequency: number
  capture_frequency_unit: 'seconds' | 'minutes' | 'hours'
  video_record: TimeValue
  video_pause: TimeValue
  // Optional on the wire: older deployment configurations on disk
  // were saved before the timelapse light strobe params existed, so
  // the load path falls back to (2 s pre, 1 s post) defaults.
  timelapse_light_pre?: TimeValue
  timelapse_light_post?: TimeValue
  // Image/video *quality* now lives in the global camera preset
  // (see CameraPreset / usePresets). These per-phase fields are retained
  // only for backward-compat with older saved configurations and are not
  // applied to hardware. focus and file-format fields were removed.
  resolution?: string
  frame_rate?: number
  iso?: string
  white_balance?: string
  exposure?: string
  sharpness?: string
  sleep_timer_enabled: boolean
  sleep_timer: TimeValue
}

export interface LightSettings {
  enabled: boolean
  mode: 'continuous' | 'interval'
  brightness: number
  match_camera_interval: boolean
  on_time: TimeValue
  off_time: TimeValue
}

export interface DescentPhase {
  camera: CameraSettings
  light: LightSettings
  auto_white_balance?: boolean
}

export interface BottomPhase {
  camera: CameraSettings
  camera_delay: TimeValue
  light: LightSettings
  light_delay: TimeValue
  auto_white_balance?: boolean
}

export interface ReleaseWeight {
  method: 'elapsed' | 'datetime'
  elapsed: TimeValue
  release_date: string
  release_time: string
}

export interface AscentPhase {
  same_as_descent: boolean
  camera: CameraSettings
  light: LightSettings
  release_weight: ReleaseWeight
  auto_white_balance?: boolean
}

export interface RecoverySettings {
  activate_mast_light: boolean
  update_frequency: string
  use_iridium: boolean
  use_lora: boolean
}

export interface DeploymentConfiguration {
  name: string
  dive_name: string
  estimated_depth: string
  descent: DescentPhase
  bottom: BottomPhase
  ascent: AscentPhase
  recovery: RecoverySettings
  created_at: string
  updated_at: string
}

export interface ConfigurationSummary {
  name: string
  created_at: string
  updated_at: string
}

// ── Camera settings + preset types ──────────────────────────────────
//
// Field names mirror the camera's native protocol keys (as forwarded by
// the br4kcam-manager), so a preset re-applies verbatim. Every field is
// optional: reads return whatever the camera reports, writes send only
// the keys you set. base/advanced are intentionally open maps so the
// experimental Advanced panel can expose the full setting surface.

export interface VideoResolution {
  width: number
  height: number
}

export interface CameraVideoSettings {
  channel?: number
  encode_profile?: number
  /** 1 = H.264, 5 = H.265 */
  encode_type?: number
  /** Supported resolutions (read-only). */
  pixel_list?: VideoResolution[]
  pic_width?: number
  pic_height?: number
  /** 0 = VBR, 1 = CBR */
  rc_mode?: number
  bitrate?: number
  /** Read-only. */
  max_framerate?: number
  frame_rate?: number
  gop?: number
}

export type CameraBaseSettings = Record<string, number | undefined>
export type CameraAdvancedSettings = Record<string, number | undefined>

export interface CameraSettingsBundle {
  video: CameraVideoSettings
  base: CameraBaseSettings
  advanced: CameraAdvancedSettings
}

export interface CameraPreset extends CameraSettingsBundle {
  name: string
  camera_model?: string
  created_at?: string
  updated_at?: string
}

export interface CameraPresetSummary {
  name: string
  camera_model: string
  created_at: string
  updated_at: string
}

export interface ActivePreset {
  name: string | null
  updated_at: string
}

// ── HTTP helpers ────────────────────────────────────────────────────

async function fetchApi<T>(endpoint: string, params?: Record<string, string>): Promise<T> {
  let url = `${API_BASE}${endpoint}`
  if (params) {
    const qs = new URLSearchParams(params).toString()
    url += `?${qs}`
  }
  const response = await fetch(url)
  if (!response.ok) {
    throw new Error(`API error: ${response.status} ${response.statusText}`)
  }
  return response.json()
}

async function postApi<T>(endpoint: string, body?: unknown): Promise<T> {
  const controller = new AbortController()
  const timeout = setTimeout(() => controller.abort(), 30000)
  let response: Response
  try {
    response = await fetch(`${API_BASE}${endpoint}`, {
      method: 'POST',
      headers: body ? { 'Content-Type': 'application/json' } : {},
      body: body ? JSON.stringify(body) : undefined,
      signal: controller.signal,
    })
  } finally {
    clearTimeout(timeout)
  }
  if (!response.ok) {
    let detail = `${response.status} ${response.statusText}`
    try {
      const errBody = await response.json() as { error?: string; blockers?: string[] }
      if (errBody?.error) detail = errBody.error
      if (errBody?.blockers?.length) detail = [detail, ...errBody.blockers].join('. ')
    } catch {
      /* non-JSON error body */
    }
    throw new Error(`API error: ${detail}`)
  }
  return response.json()
}

async function putApi<T>(endpoint: string, body?: unknown): Promise<T> {
  const response = await fetch(`${API_BASE}${endpoint}`, {
    method: 'PUT',
    headers: body ? { 'Content-Type': 'application/json' } : {},
    body: body ? JSON.stringify(body) : undefined,
  })
  if (!response.ok) {
    let detail = `${response.status} ${response.statusText}`
    try {
      const errBody = await response.json() as { error?: string }
      if (errBody?.error) detail = errBody.error
    } catch {
      /* non-JSON error body */
    }
    throw new Error(`API error: ${detail}`)
  }
  return response.json()
}

async function deleteApi<T>(endpoint: string): Promise<T> {
  const response = await fetch(`${API_BASE}${endpoint}`, { method: 'DELETE' })
  if (!response.ok) {
    throw new Error(`API error: ${response.status} ${response.statusText}`)
  }
  return response.json()
}

// ── System composables ──────────────────────────────────────────────

export function useSystemStatus() {
  const status = ref<SystemStatus | null>(null)
  const loading = ref(false)
  const error = ref<string | null>(null)

  async function fetchStatus() {
    loading.value = true
    error.value = null
    try {
      status.value = await fetchApi<SystemStatus>('/system/status')
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to fetch status'
    } finally {
      loading.value = false
    }
  }

  return { status: readonly(status), loading: readonly(loading), error: readonly(error), fetchStatus }
}

export function useBattery() {
  const battery = ref<BatteryInfo | null>(null)
  const loading = ref(false)
  const error = ref<string | null>(null)

  async function fetchBattery() {
    loading.value = true
    error.value = null
    try {
      battery.value = await fetchApi<BatteryInfo>('/system/battery')
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to fetch battery'
    } finally {
      loading.value = false
    }
  }

  return { battery: readonly(battery), loading: readonly(loading), error: readonly(error), fetchBattery }
}

export function useStorage() {
  const storage = ref<StorageInfo | null>(null)
  const loading = ref(false)
  const error = ref<string | null>(null)

  async function fetchStorage() {
    loading.value = true
    error.value = null
    try {
      storage.value = await fetchApi<StorageInfo>('/system/storage')
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to fetch storage'
    } finally {
      loading.value = false
    }
  }

  return { storage: readonly(storage), loading: readonly(loading), error: readonly(error), fetchStorage }
}

export function useSafeSurfaceStatus() {
  const status = ref<SafeSurfaceStatus | null>(null)
  const loading = ref(false)
  const error = ref<string | null>(null)

  async function fetchSafeSurfaceStatus(): Promise<SafeSurfaceStatus | null> {
    loading.value = true
    error.value = null
    try {
      status.value = await fetchApi<SafeSurfaceStatus>('/safe-surface/status')
      return status.value
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to verify safe-surface status'
      status.value = null
      return null
    } finally {
      loading.value = false
    }
  }

  return {
    status: readonly(status),
    loading: readonly(loading),
    error: readonly(error),
    fetchSafeSurfaceStatus,
  }
}

export function useBatteryCapacity() {
  const status = ref<BatteryCapacityStatus | null>(null)
  const saving = ref(false)
  const error = ref<string | null>(null)

  async function fetchBatteryCapacity(): Promise<void> {
    error.value = null
    try {
      status.value = await fetchApi<BatteryCapacityStatus>('/frame/battery-capacity')
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to read battery capacity'
    }
  }

  async function setBatteryCapacity(capacityMah: number): Promise<boolean> {
    saving.value = true
    error.value = null
    try {
      await postApi('/frame/battery-capacity', { capacity_mah: capacityMah })
      await fetchBatteryCapacity()
      return true
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to set battery capacity'
      return false
    } finally {
      saving.value = false
    }
  }

  return {
    status: readonly(status),
    saving: readonly(saving),
    error: readonly(error),
    fetchBatteryCapacity,
    setBatteryCapacity,
  }
}

export function useLocation() {
  const location = ref<LocationInfo | null>(null)
  const loading = ref(false)
  const error = ref<string | null>(null)

  async function fetchLocation() {
    loading.value = true
    error.value = null
    try {
      location.value = await fetchApi<LocationInfo>('/system/location')
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to fetch location'
    } finally {
      loading.value = false
    }
  }

  return { location: readonly(location), loading: readonly(loading), error: readonly(error), fetchLocation }
}

// ── Sensor composables ──────────────────────────────────────────────

export function useSensors() {
  const modules = ref<SensorModule[]>([])
  const loading = ref(false)
  const error = ref<string | null>(null)

  async function fetchModules() {
    loading.value = true
    error.value = null
    try {
      modules.value = await fetchApi<SensorModule[]>('/sensors/modules')
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to fetch sensors'
    } finally {
      loading.value = false
    }
  }

  async function fetchReadings(sensorId: string): Promise<SensorReading[]> {
    return await fetchApi<SensorReading[]>(`/sensors/${sensorId}/readings`)
  }

  async function updateConfig(sensorId: string, config: { sample_rate: number; enabled: boolean; calibration_file?: string | null }) {
    const response = await fetch(`${API_BASE}/sensors/${sensorId}/config`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ sensor_id: sensorId, ...config }),
    })
    if (!response.ok) throw new Error(`Failed to update sensor config: ${response.statusText}`)
    return response.json()
  }

  async function calibrateBarometer(): Promise<{ success: boolean; message?: string; error?: string }> {
    const response = await fetch(`${API_BASE}/sensors/barometer/calibrate`, { method: 'POST' })
    return response.json()
  }

  return { modules: readonly(modules), loading: readonly(loading), error: readonly(error), fetchModules, fetchReadings, updateConfig, calibrateBarometer }
}

// ── Network composables ─────────────────────────────────────────────

export function useWifiNetworks() {
  const networks = ref<WifiNetwork[]>([])
  const connectionStatus = ref<ConnectionStatus | null>(null)
  const serialNumber = ref<string | null>(null)
  const hotspotSsid = ref<string | null>(null)
  const interfaces = ref<NetworkInterface[]>([])
  const wlanState = ref<WlanState | null>(null)
  const loading = ref(false)
  const scanning = ref(false)
  const switching = ref(false)
  const error = ref<string | null>(null)

  async function fetchNetworks() {
    loading.value = true
    error.value = null
    try {
      const info = await fetchApi<NetworkFullInfo>('/network')
      networks.value = info.available_networks
      connectionStatus.value = info.connection
      serialNumber.value = info.serial_number
      hotspotSsid.value = info.hotspot_ssid
      interfaces.value = info.interfaces ?? []
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to fetch networks'
    } finally {
      loading.value = false
    }
  }

  async function fetchStatus() {
    try {
      connectionStatus.value = await fetchApi<ConnectionStatus>('/network/status')
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to fetch status'
    }
  }

  async function scanNetworks() {
    scanning.value = true
    error.value = null
    try {
      networks.value = await fetchApi<WifiNetwork[]>('/network/scan')
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to scan networks'
    } finally {
      scanning.value = false
    }
  }

  async function connectToNetwork(ssid: string, password: string): Promise<boolean> {
    loading.value = true
    error.value = null
    try {
      const result = await postApi<ConnectionStatus>('/network/connect', { ssid, password })
      connectionStatus.value = result
      return result.is_connected
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to connect'
      return false
    } finally {
      loading.value = false
    }
  }

  async function disconnectFromNetwork(): Promise<boolean> {
    loading.value = true
    error.value = null
    try {
      const result = await postApi<ConnectionStatus>('/network/disconnect')
      connectionStatus.value = result
      return !result.is_connected
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to disconnect'
      return false
    } finally {
      loading.value = false
    }
  }

  async function forgetNetwork(ssid: string): Promise<boolean> {
    try {
      await deleteApi(`/network/saved/${encodeURIComponent(ssid)}`)
      return true
    } catch {
      return false
    }
  }

  /**
   * Read the current AP/STA intent from the backend. Polled by the
   * Network Setup tab so the UI can show the post-failure banner once
   * the user reconnects to the hotspot after a busted switch attempt.
   */
  async function fetchWlanState() {
    try {
      wlanState.value = await fetchApi<WlanState>('/network/wlan/status')
    } catch (e) {
      // Backend may be momentarily unreachable while the AP is being
      // re-asserted after a failed switch — that's expected, don't
      // surface as an error.
      void e
    }
  }

  /**
   * Kick off the AP -> STA switch. Returns immediately with the new
   * ``sta_pending`` state; the caller should expect the AP-side
   * connection to drop within a few seconds. The actual outcome is
   * observable via ``fetchWlanState`` once the user is back on a
   * reachable network.
   */
  async function switchToStaMode(ssid: string, password: string): Promise<boolean> {
    switching.value = true
    error.value = null
    try {
      const result = await postApi<WlanState>('/network/wlan/connect', { ssid, password })
      wlanState.value = result
      return true
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to start WLAN switch'
      return false
    } finally {
      switching.value = false
    }
  }

  /** Tear down any STA association and put the external radio back into hotspot mode. */
  async function switchToApMode(): Promise<boolean> {
    switching.value = true
    error.value = null
    try {
      const result = await postApi<WlanState>('/network/wlan/disconnect')
      wlanState.value = result
      return true
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to restore hotspot'
      return false
    } finally {
      switching.value = false
    }
  }

  return {
    networks: readonly(networks),
    connectionStatus: readonly(connectionStatus),
    serialNumber: readonly(serialNumber),
    hotspotSsid: readonly(hotspotSsid),
    interfaces: readonly(interfaces),
    wlanState: readonly(wlanState),
    loading: readonly(loading),
    scanning: readonly(scanning),
    switching: readonly(switching),
    error: readonly(error),
    fetchNetworks,
    fetchStatus,
    fetchWlanState,
    scanNetworks,
    connectToNetwork,
    disconnectFromNetwork,
    forgetNetwork,
    switchToStaMode,
    switchToApMode,
  }
}

// ── Mission composables ─────────────────────────────────────────────

export function useMissions() {
  const missions = ref<MissionSummary[]>([])
  const currentMission = ref<Mission | null>(null)
  const loading = ref(false)
  const error = ref<string | null>(null)

  async function fetchMissions() {
    loading.value = true
    error.value = null
    try {
      missions.value = await fetchApi<MissionSummary[]>('/missions')
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to fetch missions'
    } finally {
      loading.value = false
    }
  }

  async function fetchMission(id: string) {
    loading.value = true
    error.value = null
    try {
      currentMission.value = await fetchApi<Mission>(`/missions/${id}`)
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to fetch mission'
    } finally {
      loading.value = false
    }
  }

  async function createMission(config: MissionConfig): Promise<Mission | null> {
    loading.value = true
    error.value = null
    try {
      const mission = await postApi<Mission>('/missions', config)
      await fetchMissions()
      return mission
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to create mission'
      return null
    } finally {
      loading.value = false
    }
  }

  async function startMission(id: string): Promise<boolean> {
    try {
      await postApi(`/missions/${id}/start`)
      await fetchMissions()
      return true
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to start mission'
      return false
    }
  }

  async function stopMission(id: string): Promise<boolean> {
    try {
      await postApi(`/missions/${id}/stop`)
      await fetchMissions()
      return true
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to stop mission'
      return false
    }
  }

  async function deleteMission(id: string): Promise<boolean> {
    try {
      await deleteApi(`/missions/${id}`)
      missions.value = missions.value.filter(m => m.id !== id)
      return true
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to delete mission'
      return false
    }
  }

  return {
    missions: readonly(missions),
    currentMission: readonly(currentMission),
    loading: readonly(loading),
    error: readonly(error),
    fetchMissions,
    fetchMission,
    createMission,
    startMission,
    stopMission,
    deleteMission,
  }
}

export function useDiveHistory() {
  const dives = ref<DiveHistorySummary[]>([])
  const loading = ref(false)
  const error = ref<string | null>(null)

  async function fetchDives() {
    loading.value = true
    error.value = null
    try {
      dives.value = await fetchApi<DiveHistorySummary[]>('/dive/history')
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to fetch dive history'
    } finally {
      loading.value = false
    }
  }

  async function deleteDiveRecord(id: string): Promise<boolean> {
    try {
      await deleteApi<{ success: boolean }>(
        `/dive/history/${encodeURIComponent(id)}`
      )
      dives.value = dives.value.filter(d => d.id !== id)
      return true
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to delete dive record'
      return false
    }
  }

  return {
    dives: readonly(dives),
    loading: readonly(loading),
    error: readonly(error),
    fetchDives,
    deleteDiveRecord,
  }
}

// ── Post-dive processing composables ────────────────────────────────

export type DiveProcessingStepStatus = 'pending' | 'running' | 'done' | 'skipped' | 'failed'

export interface DiveProcessingStep {
  key: string
  label: string
  status: DiveProcessingStepStatus
  /** Human-readable outcome, e.g. the USB path a step wrote to. */
  detail: string
}

export interface DiveProcessingSession {
  session_id: string
  dive_id: string
  steps: DiveProcessingStep[]
  started_at: string
  finished_at: string | null
  done: boolean
  success: boolean
  error: string | null
  safe_to_remove_usb: boolean
  /** "usb" or "internal" once preflight has chosen where the dive goes. */
  saved_to: 'usb' | 'internal' | null
  /** The dive's output folder. */
  output_dir: string | null
  /** Only the lines from the requested `from_line` onward. */
  lines: string[]
  total_lines: number
}

export interface DiveProcessingStatusResponse {
  session: DiveProcessingSession | null
}

export interface DiveProcessingStartResult {
  ok: boolean
  session_id: string | null
  /** Backend message; the 409 conflict text when another dive is busy. */
  error: string | null
  conflict: boolean
}

const PROCESSING_POLL_MS = 1500

/**
 * Processing state is module-level (like the download queue) because the
 * Previous Dives page and the app-wide status bar have to watch the same
 * run: the backend allows one job at a time, and the operator needs to see
 * it whichever screen they navigate to.
 */
const processingSession = ref<DiveProcessingSession | null>(null)
const processingLines = ref<string[]>([])
const processingStarting = ref(false)
const processingError = ref<string | null>(null)
const processingDismissedId = ref<string | null>(null)
let processingLineCursor = 0
let processingPollTimer: number | undefined

function applyProcessingStatus(next: DiveProcessingSession | null, fromLine: number) {
  if (!next) {
    processingSession.value = null
    processingLines.value = []
    processingLineCursor = 0
    return
  }
  const isNewSession = next.session_id !== processingSession.value?.session_id
  if (isNewSession || fromLine === 0) {
    processingLines.value = [...next.lines]
  } else if (next.lines.length > 0) {
    processingLines.value = [...processingLines.value, ...next.lines]
  }
  processingLineCursor = next.total_lines
  processingSession.value = next
}

function stopProcessingPolling() {
  if (processingPollTimer !== undefined) {
    clearInterval(processingPollTimer)
    processingPollTimer = undefined
  }
}

function startProcessingPolling() {
  if (processingPollTimer !== undefined) return
  processingPollTimer = window.setInterval(() => {
    void refreshProcessingStatus()
  }, PROCESSING_POLL_MS)
}

/**
 * Read the run's progress. Called with no argument it asks the backend for
 * the most recent session, which is how a reloaded page re-attaches to a
 * job that is still going.
 */
async function refreshProcessingStatus(sessionId?: string): Promise<void> {
  const target = sessionId ?? processingSession.value?.session_id
  const known = target !== undefined && target === processingSession.value?.session_id
  const fromLine = known ? processingLineCursor : 0
  const params: Record<string, string> = { from_line: String(fromLine) }
  if (target) params.session_id = target
  try {
    const res = await fetchApi<DiveProcessingStatusResponse>('/dive/process/status', params)
    applyProcessingStatus(res.session, fromLine)
  } catch {
    // A job runs for minutes over a boat-deck WiFi link; a dropped poll is
    // not a reason to abandon the progress view, the next tick retries.
    return
  }
  if (processingSession.value && !processingSession.value.done) {
    startProcessingPolling()
  } else {
    stopProcessingPolling()
  }
}

/**
 * Ask the backend to process `diveId`. Never throws: the caller gets the
 * backend's own message back so a 409 ("Already processing dive_0041…")
 * can be shown verbatim.
 */
async function startProcessing(diveId: string): Promise<DiveProcessingStartResult> {
  processingStarting.value = true
  processingError.value = null
  try {
    const response = await fetch(
      `${API_BASE}/dive/history/${encodeURIComponent(diveId)}/process`,
      { method: 'POST' },
    )
    const body = await response.json().catch(() => null) as
      { session_id?: string; dive_id?: string; error?: string } | null
    if (!response.ok) {
      const message = body?.error || `Failed to start processing (${response.status})`
      processingError.value = message
      return { ok: false, session_id: null, error: message, conflict: response.status === 409 }
    }
    const sessionId = body?.session_id ?? null
    processingDismissedId.value = null
    await refreshProcessingStatus(sessionId ?? undefined)
    return { ok: true, session_id: sessionId, error: null, conflict: false }
  } catch (e) {
    const message = e instanceof Error ? e.message : 'Failed to start processing'
    processingError.value = message
    return { ok: false, session_id: null, error: message, conflict: false }
  } finally {
    processingStarting.value = false
  }
}

export function useDiveProcessing() {
  const isProcessing = computed(
    () => processingSession.value !== null && !processingSession.value.done,
  )

  const currentStep = computed<DiveProcessingStep | null>(
    () => processingSession.value?.steps.find(s => s.status === 'running') ?? null,
  )

  const totalSteps = computed(() => processingSession.value?.steps.length ?? 0)

  const finishedSteps = computed(
    () =>
      processingSession.value?.steps.filter(
        s => s.status === 'done' || s.status === 'skipped' || s.status === 'failed',
      ).length ?? 0,
  )

  const progressPercent = computed(() => {
    if (totalSteps.value === 0) return 0
    return Math.round((finishedSteps.value / totalSteps.value) * 100)
  })

  const dismissed = computed(
    () =>
      processingSession.value !== null
      && processingDismissedId.value === processingSession.value.session_id,
  )

  /** Hide a finished run from the status bar; the run itself is untouched. */
  function dismissProcessing() {
    if (processingSession.value) {
      processingDismissedId.value = processingSession.value.session_id
    }
  }

  onMounted(() => {
    void refreshProcessingStatus()
  })

  return {
    session: readonly(processingSession),
    lines: readonly(processingLines),
    starting: readonly(processingStarting),
    error: readonly(processingError),
    isProcessing,
    currentStep,
    totalSteps,
    finishedSteps,
    progressPercent,
    dismissed,
    startProcessing,
    refreshProcessingStatus,
    dismissProcessing,
  }
}

// ── Media composables ───────────────────────────────────────────────

export function useMedia() {
  const files = ref<MediaFile[]>([])
  const mediaMissions = ref<MediaMission[]>([])
  const syncStatus = ref<SyncStatus | null>(null)
  const loading = ref(false)
  const error = ref<string | null>(null)

  async function fetchFiles(params?: {
    mission_id?: string
    media_type?: string
    search?: string
    limit?: number
    offset?: number
  }) {
    loading.value = true
    error.value = null
    try {
      const queryParams: Record<string, string> = {}
      if (params?.mission_id) queryParams.mission_id = params.mission_id
      if (params?.media_type) queryParams.type = params.media_type
      if (params?.search) queryParams.search = params.search
      if (params?.limit != null) queryParams.limit = String(params.limit)
      if (params?.offset != null) queryParams.offset = String(params.offset)
      files.value = await fetchApi<MediaFile[]>('/media/files', Object.keys(queryParams).length > 0 ? queryParams : undefined)
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to fetch media files'
    } finally {
      loading.value = false
    }
  }

  async function fetchMediaMissions() {
    loading.value = true
    error.value = null
    try {
      mediaMissions.value = await fetchApi<MediaMission[]>('/media/missions')
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to fetch media missions'
    } finally {
      loading.value = false
    }
  }

  async function deleteFile(filePath: string): Promise<boolean> {
    try {
      const params = new URLSearchParams({ path: filePath }).toString()
      const response = await fetch(`${API_BASE}/media/files?${params}`, { method: 'DELETE' })
      if (!response.ok) throw new Error(`Delete failed: ${response.statusText}`)
      files.value = files.value.filter(f => f.id !== filePath)
      return true
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to delete file'
      return false
    }
  }

  /**
   * Single-file download — delegates to the shared download queue so the
   * `<DownloadToast />` overlay shows progress feedback (preparing / starting
   * / streaming) instead of leaving the user staring at a frozen UI while
   * the backend opens the file. The file size is looked up from the
   * already-fetched `MediaFile` list so the toast can show "X.Y GB" right
   * away without an extra round-trip.
   */
  function downloadFile(filePath: string, fileName?: string) {
    const match = files.value.find(f => f.id === filePath)
    const resolvedName = fileName
      || match?.filename
      || filePath.split('/').pop()
      || 'download'
    const sizeBytes = match?.size_bytes ?? 0
    void enqueueDownload(filePath, resolvedName, sizeBytes)
  }

  /**
   * Bulk download — same surface as `downloadFile` but for an array of
   * file ids. Files are downloaded one-at-a-time with a short gap between
   * navigations; concurrent same-origin downloads can otherwise be
   * silently cancelled by the browser.
   */
  function downloadFiles(fileIds: string[]) {
    const items = fileIds
      .map(id => {
        const m = files.value.find(f => f.id === id)
        if (!m) return null
        return {
          filePath: m.id,
          fileName: m.filename,
          sizeBytes: m.size_bytes,
        }
      })
      .filter((x): x is { filePath: string; fileName: string; sizeBytes: number } => x !== null)
    if (items.length === 0) return
    void enqueueBulkDownload(items)
  }

  async function fetchSyncStatus() {
    try {
      syncStatus.value = await fetchApi<SyncStatus>('/media/sync/status')
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to fetch sync status'
    }
  }

  async function startSync(): Promise<boolean> {
    try {
      await postApi('/media/sync/start')
      await fetchSyncStatus()
      return true
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to start sync'
      return false
    }
  }

  return {
    files: readonly(files),
    mediaMissions: readonly(mediaMissions),
    syncStatus: readonly(syncStatus),
    loading: readonly(loading),
    error: readonly(error),
    fetchFiles,
    fetchMediaMissions,
    deleteFile,
    downloadFile,
    downloadFiles,
    fetchSyncStatus,
    startSync,
  }
}

// ── Configuration composables ───────────────────────────────────────

export function useConfigurations() {
  const configurations = ref<ConfigurationSummary[]>([])
  const currentConfig = ref<DeploymentConfiguration | null>(null)
  const loading = ref(false)
  const saving = ref(false)
  const error = ref<string | null>(null)

  async function fetchConfigurations() {
    loading.value = true
    error.value = null
    try {
      configurations.value = await fetchApi<ConfigurationSummary[]>('/configurations')
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to fetch configurations'
    } finally {
      loading.value = false
    }
  }

  async function loadConfiguration(name: string): Promise<DeploymentConfiguration | null> {
    loading.value = true
    error.value = null
    try {
      currentConfig.value = await fetchApi<DeploymentConfiguration>(
        `/configurations/${encodeURIComponent(name)}`
      )
      return currentConfig.value
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to load configuration'
      return null
    } finally {
      loading.value = false
    }
  }

  async function saveConfiguration(config: DeploymentConfiguration): Promise<DeploymentConfiguration | null> {
    saving.value = true
    error.value = null
    try {
      const saved = await postApi<DeploymentConfiguration>('/configurations', config)
      currentConfig.value = saved
      try {
        await fetchConfigurations()
      } catch (refreshErr) {
        const summary: ConfigurationSummary = {
          name: saved.name,
          created_at: saved.created_at,
          updated_at: saved.updated_at,
        }
        const next = configurations.value.filter(c => c.name !== saved.name)
        next.push(summary)
        next.sort((a, b) => a.name.localeCompare(b.name))
        configurations.value = next
        console.warn(
          'Configuration saved but list refresh failed:',
          refreshErr instanceof Error ? refreshErr.message : refreshErr,
        )
      }
      return saved
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to save configuration'
      return null
    } finally {
      saving.value = false
    }
  }

  async function deleteConfiguration(name: string): Promise<boolean> {
    error.value = null
    try {
      await deleteApi(`/configurations/${encodeURIComponent(name)}`)
      configurations.value = configurations.value.filter(c => c.name !== name)
      return true
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to delete configuration'
      return false
    }
  }

  function clearError() {
    error.value = null
  }

  return {
    configurations: readonly(configurations),
    currentConfig: readonly(currentConfig),
    loading: readonly(loading),
    saving: readonly(saving),
    error: readonly(error),
    fetchConfigurations,
    loadConfiguration,
    saveConfiguration,
    deleteConfiguration,
    clearError,
  }
}

// ── Camera settings + preset composables ────────────────────────────

// Dev-only mock so the camera UI can be previewed with `vite dev` when no
// vehicle/camera is reachable. It is used ONLY under import.meta.env.DEV and
// ONLY as a fallback when the real request fails, so it never affects
// production or a dev session proxied to a real camera. Remove/ignore for
// on-vehicle testing.
const DEV_MOCK_CAMERA_SETTINGS: CameraSettingsBundle = {
  video: {
    channel: 0,
    encode_profile: 2,
    encode_type: 5,
    pixel_list: [
      { width: 3840, height: 2160 },
      { width: 2560, height: 1440 },
      { width: 1920, height: 1080 },
    ],
    pic_width: 1920,
    pic_height: 1080,
    rc_mode: 0,
    bitrate: 6144,
    max_framerate: 30,
    frame_rate: 25,
    gop: 50,
  },
  base: {
    hue: 128, brightness: 140, sharpness: 128, contrast: 132, saturation: 150, gamma: 128,
    blc_level: 0, max_exposure: 100, auto_exposureEx: 0, AE_strategy_mode: 0, exposure_time: 100,
    auto_awb: 0, awb_red: 128, awb_green: 128, awb_blue: 128, awb_auto_mode: 0,
    awb_style_red: 128, awb_style_green: 128, awb_style_blue: 128,
    auto_gain_mode: 0, auto_DGain_max: 200, auto_AGain_max: 200, max_sys_gain: 200,
    manual_AGain_enable: 0, manual_AGain: 128, manual_DGain_enable: 0, manual_DGain: 128,
    antiFog: 0, frameTurbo_pro: 0, rotate: 0,
    // DORIS-managed (hidden in the editor):
    sceneMode: 0,
  },
  advanced: {
    mirror: 1, flip: 1, power_freq: 1, lens_correction: 0,
    wdr_level: 0, wdr_sensor: 0, wdr_level_sensor: 0, hlc_enable: 0,
    noiseReduction: 1, _2DNR_level: 1,
    anti_flicker: 1, low_farme_rate: 0,
    // DORIS-managed (hidden in the editor):
    color_black: 0, led_control: 2, auto_iris: 1, scene_mode: 0,
  },
}

const DEV_MOCK_PRESETS: CameraPresetSummary[] = [
  { name: 'Reef daylight', camera_model: 'radcam', created_at: new Date().toISOString(), updated_at: new Date().toISOString() },
  { name: 'Deep low-light', camera_model: 'radcam', created_at: new Date().toISOString(), updated_at: new Date().toISOString() },
]

/**
 * Live RadCam settings via the br4kcam-manager proxy. Reads/writes the
 * full video + base + advanced setting surface (experimental).
 */
export function useCameraSettings() {
  const settings = ref<CameraSettingsBundle | null>(null)
  const loading = ref(false)
  const applying = ref(false)
  const error = ref<string | null>(null)

  async function fetchSettings(): Promise<CameraSettingsBundle | null> {
    loading.value = true
    error.value = null
    try {
      settings.value = await fetchApi<CameraSettingsBundle>('/camera/settings')
      return settings.value
    } catch (e) {
      if (import.meta.env.DEV) {
        settings.value = structuredClone(DEV_MOCK_CAMERA_SETTINGS)
        error.value = null
        return settings.value
      }
      error.value = e instanceof Error ? e.message : 'Failed to read camera settings'
      return null
    } finally {
      loading.value = false
    }
  }

  async function applySettings(
    bundle: Partial<CameraSettingsBundle>,
  ): Promise<CameraSettingsBundle | null> {
    applying.value = true
    error.value = null
    try {
      const fresh = await postApi<CameraSettingsBundle>('/camera/settings', bundle)
      settings.value = fresh
      return fresh
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to apply camera settings'
      return null
    } finally {
      applying.value = false
    }
  }

  async function applyRecommended(): Promise<boolean> {
    applying.value = true
    error.value = null
    try {
      await postApi('/camera/settings/recommended')
      await fetchSettings()
      return true
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to apply recommended settings'
      return false
    } finally {
      applying.value = false
    }
  }

  async function restartCamera(): Promise<boolean> {
    try {
      await postApi('/camera/restart')
      return true
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to restart camera'
      return false
    }
  }

  return {
    settings: readonly(settings),
    loading: readonly(loading),
    applying: readonly(applying),
    error: readonly(error),
    fetchSettings,
    applySettings,
    applyRecommended,
    restartCamera,
  }
}

/**
 * Camera preset library: named, downloadable/importable setting bundles
 * persisted on the vehicle, plus the "active" preset auto-applied at
 * startup and dive start.
 */
export function usePresets() {
  const presets = ref<CameraPresetSummary[]>([])
  const activePreset = ref<ActivePreset | null>(null)
  const loading = ref(false)
  const error = ref<string | null>(null)

  async function fetchPresets() {
    loading.value = true
    error.value = null
    try {
      presets.value = await fetchApi<CameraPresetSummary[]>('/camera/presets')
    } catch (e) {
      if (import.meta.env.DEV) {
        presets.value = DEV_MOCK_PRESETS
        error.value = null
        return
      }
      error.value = e instanceof Error ? e.message : 'Failed to fetch presets'
    } finally {
      loading.value = false
    }
  }

  async function getPreset(name: string): Promise<CameraPreset | null> {
    try {
      return await fetchApi<CameraPreset>(`/camera/presets/${encodeURIComponent(name)}`)
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to load preset'
      return null
    }
  }

  async function savePreset(preset: CameraPreset): Promise<CameraPreset | null> {
    try {
      const saved = await postApi<CameraPreset>('/camera/presets', preset)
      await fetchPresets()
      return saved
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to save preset'
      return null
    }
  }

  /** Create a preset from the camera's current live settings. */
  async function snapshotPreset(name: string): Promise<CameraPreset | null> {
    try {
      const saved = await postApi<CameraPreset>('/camera/presets', { name, snapshot: true })
      await fetchPresets()
      return saved
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to snapshot camera'
      return null
    }
  }

  async function updatePreset(
    name: string,
    bundle: Partial<CameraSettingsBundle>,
  ): Promise<CameraPreset | null> {
    try {
      const saved = await putApi<CameraPreset>(
        `/camera/presets/${encodeURIComponent(name)}`,
        bundle,
      )
      await fetchPresets()
      return saved
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to update preset'
      return null
    }
  }

  async function deletePreset(name: string): Promise<boolean> {
    try {
      await deleteApi(`/camera/presets/${encodeURIComponent(name)}`)
      presets.value = presets.value.filter(p => p.name !== name)
      return true
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to delete preset'
      return false
    }
  }

  async function applyPreset(name: string): Promise<CameraSettingsBundle | null> {
    try {
      return await postApi<CameraSettingsBundle>(
        `/camera/presets/${encodeURIComponent(name)}/apply`,
      )
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to apply preset'
      return null
    }
  }

  /** Trigger a browser download of the preset JSON file. */
  function downloadPreset(name: string) {
    const url = `${API_BASE}/camera/presets/${encodeURIComponent(name)}/download`
    const a = document.createElement('a')
    a.href = url
    a.download = ''
    document.body.appendChild(a)
    a.click()
    a.remove()
  }

  /** Import a preset from a user-selected JSON file. */
  async function importPreset(file: File): Promise<CameraPreset | null> {
    try {
      const text = await file.text()
      const parsed = JSON.parse(text)
      const saved = await postApi<CameraPreset>('/camera/presets/import', parsed)
      await fetchPresets()
      return saved
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to import preset'
      return null
    }
  }

  async function fetchActivePreset() {
    try {
      activePreset.value = await fetchApi<ActivePreset>('/camera/active-preset')
    } catch (e) {
      if (import.meta.env.DEV) {
        activePreset.value = { name: 'Reef daylight', updated_at: new Date().toISOString() }
        return
      }
      error.value = e instanceof Error ? e.message : 'Failed to fetch active preset'
    }
  }

  async function setActivePreset(name: string | null): Promise<boolean> {
    try {
      activePreset.value = await putApi<ActivePreset>('/camera/active-preset', { name })
      return true
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to set active preset'
      return false
    }
  }

  return {
    presets: readonly(presets),
    activePreset: readonly(activePreset),
    loading: readonly(loading),
    error: readonly(error),
    fetchPresets,
    getPreset,
    savePreset,
    snapshotPreset,
    updatePreset,
    deletePreset,
    applyPreset,
    downloadPreset,
    importPreset,
    fetchActivePreset,
    setActivePreset,
  }
}

// ── Dive control composables ────────────────────────────────────────

export interface DiveStatus {
  param: string
  value: number | null
  active: boolean
  doris_script_state?: number | null
  doris_script_state_name?: string | null
}

export interface DiveMissionState {
  status: 'pending' | 'active' | 'completed' | 'cancelled'
  configuration_name: string
  loaded_at: string
  profile_id: number
  dive_file?: string
  activated_at?: string
  completed_at?: string
  cancelled_at?: string
}

export interface DiveStartResult {
  success: boolean
  message: string
  dive_file?: string
  profile_id?: number
  receipt?: string
  receipt_filename?: string
}

export function useDiveControl() {
  const status = ref<DiveStatus | null>(null)
  const mission = ref<DiveMissionState | null>(null)
  const loading = ref(false)
  const sitlDropLoading = ref(false)
  const error = ref<string | null>(null)

  async function startDive(configurationName?: string, diveData?: Record<string, unknown>): Promise<DiveStartResult | null> {
    loading.value = true
    error.value = null
    try {
      const body: Record<string, unknown> = {}
      if (configurationName) body.configuration = configurationName
      if (diveData) Object.assign(body, diveData)
      const result = await postApi<DiveStartResult>('/dive/start', Object.keys(body).length > 0 ? body : undefined)
      if (result.success) {
        await fetchDiveStatus()
        await fetchDiveMission()
      } else {
        error.value = result.message || 'Failed to start dive'
      }
      return result
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to start dive'
      return null
    } finally {
      loading.value = false
    }
  }

  async function stopDive(): Promise<boolean> {
    loading.value = true
    error.value = null
    try {
      const result = await postApi<{ success: boolean; message: string }>('/dive/stop')
      if (result.success) {
        await fetchDiveStatus()
        await fetchDiveMission()
      }
      return result.success
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to stop dive'
      return false
    } finally {
      loading.value = false
    }
  }

  /** ArduSub SITL: negative buoyancy so the vehicle sinks after Load Mission (SIM_BUOYANCY). */
  async function sitlSimulateWaterDrop(buoyancyNewtons = -19.6): Promise<boolean> {
    sitlDropLoading.value = true
    error.value = null
    try {
      const result = await postApi<{ success: boolean; message: string }>('/dive/sitl/simulate_drop', {
        buoyancy_newtons: buoyancyNewtons,
      })
      if (!result.success) {
        error.value = result.message ?? 'SITL simulate drop failed'
      }
      return result.success
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'SITL simulate drop failed'
      return false
    } finally {
      sitlDropLoading.value = false
    }
  }

  async function fetchDiveStatus() {
    try {
      status.value = await fetchApi<DiveStatus>('/dive/status')
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to fetch dive status'
    }
  }

  async function fetchDiveMission() {
    try {
      const res = await fetchApi<{ mission: DiveMissionState | null }>('/dive/mission')
      mission.value = res.mission
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to fetch dive mission'
    }
  }

  return {
    status: readonly(status),
    mission: readonly(mission),
    loading: readonly(loading),
    sitlDropLoading: readonly(sitlDropLoading),
    error: readonly(error),
    startDive,
    stopDive,
    sitlSimulateWaterDrop,
    fetchDiveStatus,
    fetchDiveMission,
  }
}

// ── Vehicle arming status ────────────────────────────────────────────

export interface ArmingReason {
  text: string
  severity: number
  timestamp: string
}

export interface ArmingStatus {
  armed: boolean
  armed_known: boolean
  waiting_to_arm: boolean
  reasons: ArmingReason[]
  checked_at: string
}

export function useArmingStatus() {
  const status = ref<ArmingStatus | null>(null)
  const error = ref<string | null>(null)

  async function fetchArmingStatus() {
    try {
      const next = await fetchApi<ArmingStatus>('/vehicle/arming')
      const prev = status.value
      if (!next.armed_known && prev != null) {
        // Hold the last confirmed armed bit so a dropped HEARTBEAT
        // cannot flip the top banner red, then green on the next poll.
        status.value = { ...next, armed: prev.armed }
      } else {
        status.value = next
      }
      error.value = null
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to fetch arming status'
    }
  }

  return {
    status: readonly(status),
    error: readonly(error),
    fetchArmingStatus,
  }
}

// ── Artemis composables ─────────────────────────────────────────────

export interface SerialPortInfo {
  device: string
  description: string
  hwid: string
}

export interface FirmwareUploadResult {
  path: string
  size_bytes: number
}

export function useArtemis() {
  const ports = ref<SerialPortInfo[]>([])
  const loading = ref(false)
  const error = ref<string | null>(null)

  async function fetchPorts() {
    loading.value = true
    error.value = null
    try {
      ports.value = await fetchApi<SerialPortInfo[]>('/artemis/ports')
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to fetch serial ports'
    } finally {
      loading.value = false
    }
  }

  async function uploadFirmware(file: File): Promise<FirmwareUploadResult | null> {
    loading.value = true
    error.value = null
    try {
      const response = await fetch(
        `${API_BASE}/artemis/firmware/upload?filename=${encodeURIComponent(file.name)}`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/octet-stream' },
          body: file,
        },
      )
      if (!response.ok) {
        let detail = `${response.status} ${response.statusText}`
        try {
          const body = await response.json()
          if (body?.error) detail = body.error
        } catch { /* no JSON body */ }
        throw new Error(`Firmware upload failed: ${detail}`)
      }
      return await response.json() as FirmwareUploadResult
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to upload firmware'
      return null
    } finally {
      loading.value = false
    }
  }

  return {
    ports: readonly(ports),
    loading: readonly(loading),
    error: readonly(error),
    fetchPorts,
    uploadFirmware,
  }
}

export interface FlashStatusResponse {
  session_id: string
  lines: string[]
  total_lines: number
  done: boolean
  success: boolean
  error: string | null
}

export interface ArtemisFlashResult {
  success: boolean
  message: string
}

export function useArtemisFlash() {
  const flashing = ref(false)
  const progress = ref<string[]>([])
  const result = ref<ArtemisFlashResult | null>(null)
  const error = ref<string | null>(null)

  let pollTimer: number | undefined
  let lineIndex = 0

  async function startFlash(params: {
    port: string
    firmware_path: string
    baud?: number
    timeout?: number
  }) {
    progress.value = []
    result.value = null
    error.value = null
    flashing.value = true
    lineIndex = 0

    try {
      const response = await fetch(`${API_BASE}/artemis/flash`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          port: params.port,
          firmware_path: params.firmware_path,
          baud: params.baud ?? 115200,
          timeout: params.timeout ?? 0.5,
        }),
      })
      if (!response.ok) {
        let detail = `${response.status} ${response.statusText}`
        try {
          const body = await response.json()
          if (body?.error) detail = body.error
        } catch { /* no JSON body */ }
        throw new Error(`Failed to start flash: ${detail}`)
      }
      const { session_id } = await response.json() as { session_id: string }
      pollProgress(session_id)
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to start flash'
      flashing.value = false
    }
  }

  function pollProgress(sessionId: string) {
    pollTimer = window.setInterval(async () => {
      try {
        const status = await fetchApi<FlashStatusResponse>(
          `/artemis/flash/status?session_id=${sessionId}&from_line=${lineIndex}`
        )
        if (status.lines.length > 0) {
          progress.value = [...progress.value, ...status.lines]
          lineIndex = status.total_lines
        }
        if (status.done) {
          stopPolling()
          flashing.value = false
          result.value = {
            success: status.success,
            message: status.success ? 'Upload Successful' : (status.error || 'Upload Failed'),
          }
        }
      } catch (e) {
        stopPolling()
        error.value = e instanceof Error ? e.message : 'Failed to poll flash status'
        flashing.value = false
      }
    }, 500)
  }

  function stopPolling() {
    if (pollTimer !== undefined) {
      clearInterval(pollTimer)
      pollTimer = undefined
    }
  }

  function reset() {
    stopPolling()
    flashing.value = false
    progress.value = []
    result.value = null
    error.value = null
    lineIndex = 0
  }

  return {
    flashing: readonly(flashing),
    progress: readonly(progress),
    result: readonly(result),
    error: readonly(error),
    startFlash,
    reset,
    stopPolling,
  }
}

// ── Notification types ──────────────────────────────────────────────

export interface NotificationItemApi {
  id: string
  type: 'info' | 'warning' | 'success' | 'error'
  category: 'mission' | 'system' | 'network' | 'software'
  title: string
  message: string
  timestamp: string
  read: boolean
  link_to: string | null
}

export interface NotificationSettingsApi {
  mission_alerts: boolean
  system_warnings: boolean
  network_status: boolean
  software_updates: boolean
}

// ── Notification composables ────────────────────────────────────────

export function useNotifications() {
  const notifications = ref<NotificationItemApi[]>([])
  const unreadCount = ref(0)
  const settings = ref<NotificationSettingsApi | null>(null)
  const loading = ref(false)
  const error = ref<string | null>(null)

  async function fetchNotifications() {
    loading.value = true
    error.value = null
    try {
      notifications.value = await fetchApi<NotificationItemApi[]>('/notifications')
      unreadCount.value = notifications.value.filter(n => !n.read).length
    } catch (e) {
      error.value = e instanceof Error ? e.message : 'Failed to fetch notifications'
    } finally {
      loading.value = false
    }
  }

  async function fetchUnreadCount() {
    try {
      const result = await fetchApi<{ count: number }>('/notifications/unread-count')
      unreadCount.value = result.count
    } catch {
      // silently ignore badge poll failures
    }
  }

  async function markAsRead(id: string): Promise<boolean> {
    try {
      await postApi<{ success: boolean }>(`/notifications/${encodeURIComponent(id)}/read`)
      notifications.value = notifications.value.map(n =>
        n.id === id ? { ...n, read: true } : n
      )
      unreadCount.value = notifications.value.filter(n => !n.read).length
      return true
    } catch {
      return false
    }
  }

  async function markAllRead(): Promise<boolean> {
    try {
      await postApi<{ success: boolean }>('/notifications/read-all')
      notifications.value = notifications.value.map(n => ({ ...n, read: true }))
      unreadCount.value = 0
      return true
    } catch {
      return false
    }
  }

  async function deleteNotification(id: string): Promise<boolean> {
    try {
      await deleteApi<{ success: boolean }>(`/notifications/${encodeURIComponent(id)}`)
      notifications.value = notifications.value.filter(n => n.id !== id)
      unreadCount.value = notifications.value.filter(n => !n.read).length
      return true
    } catch {
      return false
    }
  }

  async function fetchSettings() {
    try {
      settings.value = await fetchApi<NotificationSettingsApi>('/notifications/settings')
    } catch {
      // use defaults
    }
  }

  async function updateSettings(newSettings: NotificationSettingsApi): Promise<boolean> {
    try {
      const response = await fetch(`${API_BASE}/notifications/settings`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(newSettings),
      })
      if (!response.ok) return false
      settings.value = await response.json()
      return true
    } catch {
      return false
    }
  }

  return {
    notifications: readonly(notifications),
    unreadCount: readonly(unreadCount),
    settings: readonly(settings),
    loading: readonly(loading),
    error: readonly(error),
    fetchNotifications,
    fetchUnreadCount,
    markAsRead,
    markAllRead,
    deleteNotification,
    fetchSettings,
    updateSettings,
  }
}

// ── Storage migration status ────────────────────────────────────────

export interface StorageMigrationStatus {
  state: 'idle' | 'checking' | 'mounting' | 'configuring' | 'done' | 'skipped' | 'error'
  message: string
  error: string
}

export function useStorageMigration() {
  const status = ref<StorageMigrationStatus | null>(null)

  async function fetchMigrationStatus() {
    try {
      status.value = await fetchApi<StorageMigrationStatus>('/system/storage/migration')
    } catch {
      // backend not reachable yet, ignore
    }
  }

  const isActive = computed(() => {
    if (!status.value) return false
    return ['checking', 'mounting', 'configuring'].includes(status.value.state)
  })

  const isError = computed(() => status.value?.state === 'error')

  return {
    status: readonly(status),
    isActive: readonly(isActive),
    isError: readonly(isError),
    fetchMigrationStatus,
  }
}

// ── Health check ────────────────────────────────────────────────────

export async function checkHealth(): Promise<boolean> {
  try {
    await fetchApi('/health')
    return true
  } catch {
    return false
  }
}
