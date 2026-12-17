<script setup lang="ts">
import { ref, computed, watch, nextTick, onMounted, onUnmounted } from 'vue'
import type { ComponentPublicInstance } from 'vue'
import {
  Database, Calendar, Clock, MapPin, Camera, Image, FileText, Play,
  Download, Trash2, AlertTriangle, Archive, Search, X, Loader2,
  Cog, RefreshCw, ChevronDown, ChevronUp, Circle, CircleCheck, CircleMinus,
  CircleX, Usb
} from 'lucide-vue-next'
import { useDiveHistory, useDiveProcessing, useMedia } from '../composables/useApi'
import { enqueueBulkDownload } from '../composables/useDownloads'
import { parseBackendDateTime } from '../parseBackendTime'
import type { DiveHistorySummary, DiveProcessingState, MediaFile } from '../composables/useApi'
import type { Screen, DiveData } from '../types'

const emit = defineEmits<{
  navigate: [screen: Screen, diveData?: DiveData]
}>()

const { dives: apiDives, loading, error, fetchDives, deleteDiveRecord } = useDiveHistory()
const { files: mediaFiles, fetchFiles } = useMedia()
const {
  session: processingSession,
  lines: processingLines,
  starting: processingStarting,
  isProcessing,
  finishedSteps,
  totalSteps,
  startProcessing,
} = useDiveProcessing()

function mcapDownloadHref(relativePath: string): string {
  return `/api/v1/media/download?path=${encodeURIComponent(relativePath)}`
}

function scientificCsvHref(diveId: string): string {
  return `/api/v1/dive/history/${encodeURIComponent(diveId)}/export/scientific.csv`
}

function formatStatusLabel(status: string): string {
  const s = status.toLowerCase()
  if (s === 'active') return 'Active'
  if (s === 'completed') return 'Completed'
  if (s === 'cancelled') return 'Cancelled'
  return status
}

interface DisplayMission {
  id: string
  name: string
  configuration: string
  status: string
  statusLabel: string
  dateDisplay: string
  /** 24-hour hh:mm UTC */
  timeDisplay: string
  dateMs: number
  duration: string
  /** Start fix (or '—'); used for the View Media handoff. */
  location: string
  startLocation: string | null
  endLocation: string | null
  maxDepthLabel: string
  maxDepthFromLog: boolean
  mcapRelativePath: string | null
  images: number
  videos: number
  /** null on dives recorded before processing became operator-triggered. */
  processingState: DiveProcessingState | null
  processingError: string | null
  processingFinishedAt: string | null
}

const previousMissions = computed<DisplayMission[]>(() => {
  return apiDives.value.map((m: DiveHistorySummary) => {
    const dt = parseBackendDateTime(String(m.date))
    const dateMs = Number.isNaN(dt.getTime()) ? 0 : dt.getTime()
    const md =
      m.max_depth != null && Number.isFinite(m.max_depth) && m.max_depth > 0
        ? `${m.max_depth}m`
        : '—'
    const logMd = m.log_max_depth_m
    const maxDepthFromLog =
      logMd != null && Number.isFinite(logMd) && logMd > 0
    return {
      id: m.id,
      name: m.name,
      configuration: (m.configuration ?? '').trim(),
      status: m.status,
      statusLabel: formatStatusLabel(m.status),
      dateDisplay: dt.toLocaleDateString(undefined, {
        timeZone: 'UTC',
        month: 'short',
        day: 'numeric',
        year: 'numeric',
      }),
      timeDisplay:
        dt.toLocaleTimeString(undefined, {
          timeZone: 'UTC',
          hour: '2-digit',
          minute: '2-digit',
          hour12: false,
        }) + ' UTC',
      dateMs,
      duration: m.duration,
      location: m.start_location?.trim() ? m.start_location : (m.location?.trim() ? m.location : '—'),
      startLocation: m.start_location?.trim() ? m.start_location : (m.location?.trim() ? m.location : null),
      endLocation: m.end_location?.trim() ? m.end_location : null,
      maxDepthLabel: md,
      maxDepthFromLog,
      mcapRelativePath: m.mcap_relative_path ?? null,
      images: m.image_count,
      videos: m.video_count,
      processingState: m.processing_state ?? null,
      processingError: m.processing_error ?? null,
      processingFinishedAt: m.processing_finished_at ?? null,
    }
  })
})

let pollInterval: number | undefined

onMounted(() => {
  fetchDives()
  pollInterval = setInterval(fetchDives, 15000) as unknown as number
})

onUnmounted(() => {
  if (pollInterval) clearInterval(pollInterval)
})

const selectedMission = ref<string | null>(null)
const nameFilter = ref('')
const dateSort = ref<'recent' | 'oldest'>('recent')
const isDeleting = ref(false)

// Per-dive CSV export state. The export parses the dive's .mcap, which can
// take tens of seconds on the vehicle when no pre-generated copy exists, so
// we fetch it explicitly and show a spinner instead of using a bare link.
const exportingIds = ref<Set<string>>(new Set())
const exportErrors = ref<Record<string, string>>({})

function filenameFromContentDisposition(header: string | null, fallback: string): string {
  if (!header) return fallback
  const match = /filename\*?=(?:UTF-8'')?"?([^"';]+)"?/i.exec(header)
  return match ? decodeURIComponent(match[1].trim()) : fallback
}

async function handleExportCsv(mission: DisplayMission) {
  if (exportingIds.value.has(mission.id)) return
  exportingIds.value = new Set(exportingIds.value).add(mission.id)
  if (exportErrors.value[mission.id]) {
    const next = { ...exportErrors.value }
    delete next[mission.id]
    exportErrors.value = next
  }
  try {
    const res = await fetch(scientificCsvHref(mission.id))
    if (!res.ok) throw new Error(`HTTP ${res.status}`)
    const blob = await res.blob()
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    // Backend names the file <YYYYMMDDtHHMMSS>_<dive_name>_dive_data.csv via
    // Content-Disposition; honor it, falling back to the dive id.
    a.download = filenameFromContentDisposition(
      res.headers.get('Content-Disposition'),
      `${mission.id}_dive_data.csv`,
    )
    document.body.appendChild(a)
    a.click()
    a.remove()
    URL.revokeObjectURL(url)
  } catch (e) {
    exportErrors.value = {
      ...exportErrors.value,
      [mission.id]: 'Export failed. Please try again.',
    }
  } finally {
    const next = new Set(exportingIds.value)
    next.delete(mission.id)
    exportingIds.value = next
  }
}

// Per-dive bulk download state. "Download Media" grabs images + videos;
// "Download All Files" adds data files. Both join media to the dive by
// dive_name (the same key the media browser uses) and stream through the
// shared download queue so the global <DownloadToast /> shows progress.
const downloadingMediaIds = ref<Set<string>>(new Set())
const downloadingAllIds = ref<Set<string>>(new Set())
const downloadErrors = ref<Record<string, string>>({})

function setDownloadError(missionId: string, message: string) {
  downloadErrors.value = { ...downloadErrors.value, [missionId]: message }
}

function clearDownloadError(missionId: string) {
  if (downloadErrors.value[missionId]) {
    const next = { ...downloadErrors.value }
    delete next[missionId]
    downloadErrors.value = next
  }
}

function withId(set: Set<string>, id: string, present: boolean): Set<string> {
  const next = new Set(set)
  if (present) next.add(id)
  else next.delete(id)
  return next
}

async function diveMediaFiles(mission: DisplayMission): Promise<MediaFile[]> {
  // Fetch generously: the endpoint has no dive_name filter, so we pull the
  // flat file list and join client-side. A high limit avoids truncating a
  // dive's files in a "download all" action when many dives are on disk.
  await fetchFiles({ limit: 5000 })
  const want = mission.name.trim().toLowerCase()
  if (!want) return []
  return mediaFiles.value.filter(f => (f.dive_name ?? '').trim().toLowerCase() === want)
}

function toDownloadItems(rows: MediaFile[]) {
  return rows.map(f => ({ filePath: f.id, fileName: f.filename, sizeBytes: f.size_bytes }))
}

async function handleDownloadMedia(mission: DisplayMission) {
  if (downloadingMediaIds.value.has(mission.id)) return
  downloadingMediaIds.value = withId(downloadingMediaIds.value, mission.id, true)
  clearDownloadError(mission.id)
  try {
    const rows = (await diveMediaFiles(mission)).filter(
      f => f.media_type === 'image' || f.media_type === 'video',
    )
    const items = toDownloadItems(rows)
    if (items.length === 0) {
      setDownloadError(mission.id, 'No media files found for this dive.')
      return
    }
    await enqueueBulkDownload(items)
  } catch {
    setDownloadError(mission.id, 'Download failed. Please try again.')
  } finally {
    downloadingMediaIds.value = withId(downloadingMediaIds.value, mission.id, false)
  }
}

async function handleDownloadAllFiles(mission: DisplayMission) {
  if (downloadingAllIds.value.has(mission.id)) return
  downloadingAllIds.value = withId(downloadingAllIds.value, mission.id, true)
  clearDownloadError(mission.id)
  try {
    const rows = await diveMediaFiles(mission)
    const items = toDownloadItems(rows)
    if (items.length === 0) {
      setDownloadError(mission.id, 'No files found for this dive.')
      return
    }
    await enqueueBulkDownload(items)
  } catch {
    setDownloadError(mission.id, 'Download failed. Please try again.')
  } finally {
    downloadingAllIds.value = withId(downloadingAllIds.value, mission.id, false)
  }
}

// Post-dive processing. The backend runs one job at a time and the live
// session is shared app-wide, so the card state comes from the session when
// it belongs to this dive and falls back to the stored history state.
const processingStartErrors = ref<Record<string, string>>({})
const stepsPanelOpen = ref(true)

// The panel lives inside the dive `v-for`, so a plain template ref would be
// collected into an array; a function ref keeps hold of the single console
// element that is actually rendered.
const processingLogEl = ref<HTMLElement | null>(null)

function setProcessingLogEl(el: Element | ComponentPublicInstance | null) {
  processingLogEl.value = el instanceof HTMLElement ? el : null
}

function isLiveDive(missionId: string): boolean {
  return processingSession.value?.dive_id === missionId
}

const liveSteps = computed(() => processingSession.value?.steps ?? [])

const liveStepNumber = computed(
  () => Math.min(finishedSteps.value + 1, Math.max(totalSteps.value, 1)),
)

function processingStateFor(mission: DisplayMission): DiveProcessingState {
  const live = processingSession.value
  if (live && live.dive_id === mission.id) {
    if (!live.done) return 'running'
    return live.success ? 'complete' : 'failed'
  }
  return mission.processingState ?? 'pending'
}

function processingErrorFor(mission: DisplayMission): string | null {
  const live = processingSession.value
  if (live && live.dive_id === mission.id && live.done && !live.success) {
    return live.error ?? 'Processing failed'
  }
  return mission.processingError
}

function processedAtLabel(mission: DisplayMission): string {
  if (!mission.processingFinishedAt) return 'Run post-dive processing again'
  const dt = parseBackendDateTime(mission.processingFinishedAt)
  if (Number.isNaN(dt.getTime())) return 'Run post-dive processing again'
  return `Processed ${dt.toLocaleString(undefined, { timeZone: 'UTC' })} UTC`
}

async function handleProcessDive(mission: DisplayMission) {
  if (isProcessing.value || processingStarting.value) return
  if (processingStartErrors.value[mission.id]) {
    const next = { ...processingStartErrors.value }
    delete next[mission.id]
    processingStartErrors.value = next
  }
  const result = await startProcessing(mission.id)
  if (!result.ok) {
    processingStartErrors.value = {
      ...processingStartErrors.value,
      [mission.id]: result.error ?? 'Could not start processing. Please try again.',
    }
  }
}

watch(() => processingSession.value?.session_id, () => {
  stepsPanelOpen.value = true
})

// A finished run rewrites the dive record, so pull the list immediately
// instead of waiting out the 15 s poll.
watch(() => processingSession.value?.done, (done, wasDone) => {
  if (done && !wasDone) fetchDives()
})

watch(processingLines, async () => {
  await nextTick()
  if (processingLogEl.value) {
    processingLogEl.value.scrollTop = processingLogEl.value.scrollHeight
  }
})

const filteredMissions = computed(() => {
  return previousMissions.value
    .filter(mission => mission.name.toLowerCase().includes(nameFilter.value.toLowerCase()))
    .sort((a, b) => {
      return dateSort.value === 'recent' ? b.dateMs - a.dateMs : a.dateMs - b.dateMs
    })
})

const handleViewMedia = (mission: DisplayMission) => {
  const diveData: DiveData = {
    name: mission.name,
    date: `${mission.dateDisplay} · ${mission.timeDisplay}`,
    duration: mission.duration,
    maxDepth: mission.maxDepthLabel,
    location: mission.location,
    images: mission.images,
    videos: mission.videos
  }
  emit('navigate', 'viewmedia', diveData)
}

const handleDeleteMission = async () => {
  if (!selectedMission.value) return
  isDeleting.value = true
  const ok = await deleteDiveRecord(selectedMission.value)
  if (ok) selectedMission.value = null
  isDeleting.value = false
}
</script>

<template>
  <div class="max-w-6xl mx-auto px-4 py-6 md:py-8">
    <div
      class="backdrop-blur-sm rounded-xl p-6 border"
      style="background-color: rgba(0, 77, 100, 0.4); border-color: rgba(65, 185, 195, 0.3)"
    >
      <h1 class="text-white text-2xl mb-6 flex items-center gap-2">
        <Database class="w-6 h-6" style="color: #96EEF2" />
        Previous Dives
      </h1>

      <!-- Filter Section -->
      <div class="mb-6 grid grid-cols-1 md:grid-cols-2 gap-4">
        <div>
          <label class="block text-sm mb-2" style="color: #96EEF2">Filter by Name</label>
          <div class="relative">
            <Search
              class="absolute left-3 top-1/2 transform -translate-y-1/2 w-4 h-4"
              style="color: #41B9C3"
            />
            <input
              v-model="nameFilter"
              type="text"
              placeholder="Search dive name..."
              class="w-full pl-10 pr-10 py-2 rounded-lg text-white placeholder-gray-400 focus:outline-none"
              style="background-color: rgba(14, 36, 70, 0.7); border: 1px solid rgba(65, 185, 195, 0.3)"
            />
            <button
              v-if="nameFilter"
              @click="nameFilter = ''"
              class="absolute right-3 top-1/2 transform -translate-y-1/2 hover:opacity-70 transition-opacity"
            >
              <X class="w-4 h-4" style="color: #96EEF2" />
            </button>
          </div>
        </div>

        <div>
          <label class="block text-sm mb-2" style="color: #96EEF2">Sort by Date</label>
          <div class="relative">
            <Calendar
              class="absolute left-3 top-1/2 transform -translate-y-1/2 w-4 h-4"
              style="color: #41B9C3"
            />
            <select
              v-model="dateSort"
              class="w-full pl-10 pr-4 py-2 rounded-lg text-white focus:outline-none appearance-none cursor-pointer"
              style="background-color: rgba(14, 36, 70, 0.7); border: 1px solid rgba(65, 185, 195, 0.3)"
            >
              <option value="recent">Recent</option>
              <option value="oldest">Oldest</option>
            </select>
          </div>
        </div>
      </div>

      <div
        v-if="error"
        class="mb-4 rounded-lg px-4 py-3 text-sm"
        style="background-color: rgba(221, 44, 29, 0.15); color: #FF4757; border: 1px solid rgba(221, 44, 29, 0.35)"
      >
        {{ error }}
      </div>

      <!-- Results Count -->
      <div
        v-if="nameFilter && !loading"
        class="mb-4 text-sm"
        style="color: #96EEF2"
      >
        Showing {{ filteredMissions.length }} of {{ previousMissions.length }} dives
      </div>

      <!-- Loading (initial) -->
      <div
        v-if="loading && previousMissions.length === 0"
        class="rounded-lg p-8 text-center"
        style="background-color: rgba(14, 36, 70, 0.5); border: 1px solid rgba(65, 185, 195, 0.2)"
      >
        <Database class="w-12 h-12 mx-auto mb-3" style="color: #41B9C3; opacity: 0.5" />
        <p class="text-white text-lg mb-2">Loading dives...</p>
        <p class="text-sm" style="color: #96EEF2">Fetching dive history</p>
      </div>

      <!-- Empty / no matches (not loading) -->
      <div
        v-else-if="filteredMissions.length === 0"
        class="rounded-lg p-8 text-center"
        style="background-color: rgba(14, 36, 70, 0.5); border: 1px solid rgba(65, 185, 195, 0.2)"
      >
        <Search class="w-12 h-12 mx-auto mb-3" style="color: #41B9C3; opacity: 0.5" />
        <p class="text-white text-lg mb-2">No dives found</p>
        <p v-if="nameFilter" class="text-sm" style="color: #96EEF2">Try adjusting your filters</p>
        <p v-else class="text-sm" style="color: #96EEF2">Start a dive from Home to create a record here.</p>
      </div>

      <!-- Dives List -->
      <div v-else class="space-y-3">
        <div
          v-for="mission in filteredMissions"
          :key="mission.id"
          class="rounded-lg p-5 transition-all hover:bg-slate-700/50"
          style="background-color: rgba(14, 36, 70, 0.5); border: 1px solid rgba(65, 185, 195, 0.2)"
        >
          <div class="flex flex-col md:flex-row md:items-start md:justify-between gap-4">
            <div class="flex-1 min-w-0">
              <!-- Name + Status -->
              <div class="flex flex-wrap items-center gap-2 sm:gap-3 mb-3">
                <h3 class="text-white text-base sm:text-lg break-all">{{ mission.name }}</h3>
                <span
                  class="px-2 py-1 rounded text-xs flex-shrink-0"
                  style="background-color: rgba(252, 216, 105, 0.2); color: #FCD869"
                >
                  {{ mission.statusLabel }}
                </span>
              </div>
              <p
                v-if="mission.configuration"
                class="text-xs mb-3 break-all"
                style="color: #96EEF2"
              >
                Configuration: {{ mission.configuration }}
              </p>

              <!-- Info Grid -->
              <div class="grid grid-cols-1 md:grid-cols-4 gap-3 mb-3">
                <div class="flex items-center gap-2">
                  <Calendar class="w-4 h-4 flex-shrink-0" style="color: #96EEF2" />
                  <span class="text-sm" style="color: #96EEF2">
                    {{ mission.dateDisplay }}
                    <span class="mx-1 opacity-50">·</span>
                    <span style="color: #FCD869">{{ mission.timeDisplay }}</span>
                  </span>
                </div>
                <div class="flex items-center gap-2">
                  <Clock class="w-4 h-4" style="color: #96EEF2" />
                  <span class="text-sm" style="color: #96EEF2">{{ mission.duration }}</span>
                </div>
                <div class="flex items-start gap-2">
                  <MapPin class="w-4 h-4 flex-shrink-0 mt-0.5" style="color: #96EEF2" />
                  <div class="text-sm min-w-0" style="color: #96EEF2">
                    <template v-if="mission.startLocation || mission.endLocation">
                      <div v-if="mission.startLocation" class="break-words">
                        <span class="opacity-60">Start:</span> {{ mission.startLocation }}
                      </div>
                      <div v-if="mission.endLocation" class="break-words">
                        <span class="opacity-60">End:</span> {{ mission.endLocation }}
                      </div>
                    </template>
                    <span v-else>—</span>
                  </div>
                </div>
                <div class="flex items-center gap-2 flex-wrap">
                  <span class="text-sm" style="color: #96EEF2">
                    Max depth: {{ mission.maxDepthLabel }}
                    <span
                      v-if="mission.maxDepthFromLog"
                      class="text-xs opacity-75 ml-1"
                    >(log)</span>
                  </span>
                </div>
              </div>

              <!-- Media Counts -->
              <div class="flex items-center gap-4">
                <div class="flex items-center gap-2">
                  <Camera class="w-4 h-4" style="color: #41B9C3" />
                  <span class="text-sm" style="color: #96EEF2">{{ mission.images }} images</span>
                </div>
                <div class="flex items-center gap-2">
                  <Image class="w-4 h-4" style="color: #41B9C3" />
                  <span class="text-sm" style="color: #96EEF2">{{ mission.videos }} videos</span>
                </div>
              </div>
            </div>

            <!-- Action Buttons (vertical stack on right) -->
            <div class="flex flex-col gap-2 flex-shrink-0">
              <div
                v-if="processingStateFor(mission) === 'complete'"
                class="flex items-center gap-2"
              >
                <span
                  class="flex-1 px-4 py-2 rounded-lg flex items-center justify-center gap-2 text-sm whitespace-nowrap"
                  style="background-color: rgba(0, 212, 170, 0.12); border: 1px solid rgba(0, 212, 170, 0.35); color: #00D4AA"
                  :title="processedAtLabel(mission)"
                >
                  <CircleCheck class="w-4 h-4 flex-shrink-0" />
                  Processed
                </span>
                <button
                  type="button"
                  @click="handleProcessDive(mission)"
                  :disabled="isProcessing || processingStarting"
                  title="Run post-dive processing again — safe to repeat"
                  class="px-3 py-2 rounded-lg flex items-center gap-2 text-sm whitespace-nowrap transition-all hover:opacity-90 disabled:opacity-50 disabled:cursor-not-allowed"
                  style="background-color: rgba(65, 185, 195, 0.2); border: 1px solid #41B9C3; color: #41B9C3"
                >
                  <RefreshCw class="w-4 h-4 flex-shrink-0" />
                  Run again
                </button>
              </div>
              <button
                v-else-if="processingStateFor(mission) === 'running'"
                type="button"
                disabled
                title="Building videos, collecting logs and copying files to the USB stick"
                class="px-4 py-2 rounded-lg flex items-center justify-center gap-2 text-sm whitespace-nowrap opacity-70 cursor-wait"
                style="background-color: rgba(0, 212, 170, 0.2); border: 1px solid rgba(0, 212, 170, 0.5); color: #00D4AA"
              >
                <Loader2 class="w-4 h-4 flex-shrink-0 animate-spin" />
                Processing…
              </button>
              <button
                v-else-if="processingStateFor(mission) === 'failed'"
                type="button"
                @click="handleProcessDive(mission)"
                :disabled="isProcessing || processingStarting"
                :title="processingErrorFor(mission) ?? 'Processing failed — run it again'"
                class="px-4 py-2 rounded-lg flex items-center justify-center gap-2 text-sm whitespace-nowrap transition-all hover:opacity-90 disabled:opacity-50 disabled:cursor-not-allowed"
                style="background-color: rgba(221, 44, 29, 0.2); border: 1px solid #DD2C1D; color: #DD2C1D"
              >
                <AlertTriangle class="w-4 h-4 flex-shrink-0" />
                Retry
              </button>
              <button
                v-else
                type="button"
                @click="handleProcessDive(mission)"
                :disabled="isProcessing || processingStarting"
                title="Build the dive videos, collect the logs and copy everything to the USB stick"
                class="px-4 py-2 rounded-lg flex items-center justify-center gap-2 text-sm whitespace-nowrap transition-all hover:opacity-90 disabled:opacity-50 disabled:cursor-not-allowed"
                style="background-color: rgba(0, 212, 170, 0.2); border: 1px solid rgba(0, 212, 170, 0.5); color: #00D4AA"
              >
                <Cog class="w-4 h-4 flex-shrink-0" />
                Process Dive
              </button>
              <span
                v-if="processingStateFor(mission) === 'failed' && processingErrorFor(mission)"
                class="text-xs text-center break-words"
                style="color: #FF4757; max-width: 16rem"
              >
                {{ processingErrorFor(mission) }}
              </span>
              <span
                v-if="processingStartErrors[mission.id]"
                class="text-xs text-center break-words"
                style="color: #FCD869; max-width: 16rem"
              >
                {{ processingStartErrors[mission.id] }}
              </span>
              <a
                v-if="mission.mcapRelativePath"
                :href="mcapDownloadHref(mission.mcapRelativePath)"
                class="px-4 py-2 rounded-lg flex items-center justify-center gap-2 text-sm whitespace-nowrap transition-all hover:opacity-90 no-underline"
                style="background-color: rgba(65, 185, 195, 0.25); border: 1px solid #41B9C3; color: #96EEF2"
                target="_blank"
                rel="noopener noreferrer"
              >
                <Archive class="w-4 h-4 flex-shrink-0" />
                Download MCAP
              </a>
              <span
                v-else
                class="px-4 py-2 rounded-lg flex items-center justify-center gap-2 text-sm whitespace-nowrap opacity-50 cursor-not-allowed"
                style="background-color: rgba(14, 36, 70, 0.5); border: 1px solid rgba(65, 185, 195, 0.2); color: #96EEF2"
                title="No recorder .mcap matched this dive’s time window"
              >
                <Archive class="w-4 h-4 flex-shrink-0" />
                No MCAP linked
              </span>
              <button
                type="button"
                @click="handleExportCsv(mission)"
                :disabled="exportingIds.has(mission.id)"
                class="px-4 py-2 rounded-lg flex items-center justify-center gap-2 text-sm whitespace-nowrap transition-all hover:opacity-90 disabled:opacity-70 disabled:cursor-wait"
                style="background-color: rgba(0, 212, 170, 0.2); border: 1px solid rgba(0, 212, 170, 0.5); color: #00D4AA"
                :title="exportingIds.has(mission.id) ? 'Reading the recorder log — long dives can take a minute' : (mission.mcapRelativePath ? 'Dive-data header plus per-timestamp system + science telemetry (depth, temperature, state, battery, relay, GPS) from the recorder log' : 'Dive metadata and any telemetry we could read from the linked log')"
              >
                <Loader2 v-if="exportingIds.has(mission.id)" class="w-4 h-4 flex-shrink-0 animate-spin" />
                <Download v-else class="w-4 h-4 flex-shrink-0" />
                {{ exportingIds.has(mission.id) ? 'Generating CSV…' : 'Export dive data (CSV)' }}
              </button>
              <span
                v-if="exportErrors[mission.id]"
                class="text-xs text-center"
                style="color: #FF4757"
              >
                {{ exportErrors[mission.id] }}
              </span>
              <button
                type="button"
                disabled
                title="Not available yet"
                class="px-4 py-2 rounded-lg flex items-center gap-2 text-sm whitespace-nowrap opacity-45 cursor-not-allowed"
                style="background-color: #41B9C3; color: white"
              >
                <FileText class="w-4 h-4" />
                View Log File
              </button>
              <button
                type="button"
                class="px-4 py-2 rounded-lg transition-all hover:opacity-90 flex items-center gap-2 text-sm whitespace-nowrap"
                style="background-color: #96EEF2; color: #0E2446"
                @click="emit('navigate', 'media')"
              >
                <Database class="w-4 h-4" />
                View Data Files
              </button>
              <button
                class="px-4 py-2 rounded-lg transition-all hover:opacity-90 flex items-center gap-2 text-sm whitespace-nowrap"
                style="background-color: #FF9937; color: white"
                @click="handleViewMedia(mission)"
              >
                <Play class="w-4 h-4" />
                View Media
              </button>
              <button
                type="button"
                @click="handleDownloadMedia(mission)"
                :disabled="downloadingMediaIds.has(mission.id)"
                title="Download all images and videos from this dive"
                class="px-4 py-2 rounded-lg flex items-center gap-2 text-sm whitespace-nowrap transition-all hover:opacity-90 disabled:opacity-70 disabled:cursor-wait"
                style="background-color: rgba(65, 185, 195, 0.3); border: 1px solid #41B9C3; color: #96EEF2"
              >
                <Loader2 v-if="downloadingMediaIds.has(mission.id)" class="w-4 h-4 animate-spin" />
                <Download v-else class="w-4 h-4" />
                {{ downloadingMediaIds.has(mission.id) ? 'Starting…' : 'Download Media' }}
              </button>
              <button
                type="button"
                @click="handleDownloadAllFiles(mission)"
                :disabled="downloadingAllIds.has(mission.id)"
                title="Download all images, videos and data files from this dive"
                class="px-4 py-2 rounded-lg flex items-center gap-2 text-sm whitespace-nowrap transition-all hover:opacity-90 disabled:opacity-70 disabled:cursor-wait"
                style="background-color: rgba(65, 185, 195, 0.2); border: 1px solid #41B9C3; color: #41B9C3"
              >
                <Loader2 v-if="downloadingAllIds.has(mission.id)" class="w-4 h-4 animate-spin" />
                <Archive v-else class="w-4 h-4" />
                {{ downloadingAllIds.has(mission.id) ? 'Starting…' : 'Download All Files' }}
              </button>
              <span
                v-if="downloadErrors[mission.id]"
                class="text-xs text-center"
                style="color: #FF4757"
              >
                {{ downloadErrors[mission.id] }}
              </span>
              <button
                class="px-4 py-2 rounded-lg transition-all hover:opacity-90 flex items-center gap-2 text-sm whitespace-nowrap"
                style="background-color: rgba(221, 44, 29, 0.2); border: 1px solid #DD2C1D; color: #DD2C1D"
                @click="selectedMission = mission.id"
              >
                <Trash2 class="w-4 h-4" />
                Delete Dive
              </button>
            </div>
          </div>

          <!-- Processing progress for the dive currently being processed -->
          <div
            v-if="isLiveDive(mission.id)"
            class="mt-4 rounded-lg overflow-hidden"
            style="background-color: rgba(0, 0, 0, 0.25); border: 1px solid rgba(65, 185, 195, 0.25)"
          >
            <button
              type="button"
              class="w-full px-4 py-2.5 flex items-center justify-between gap-3 text-sm text-left transition-all hover:opacity-90"
              @click="stepsPanelOpen = !stepsPanelOpen"
            >
              <span class="flex items-center gap-2 min-w-0" style="color: #96EEF2">
                <Loader2
                  v-if="!processingSession?.done"
                  class="w-4 h-4 flex-shrink-0 animate-spin"
                  style="color: #FCD869"
                />
                <CircleCheck
                  v-else-if="processingSession?.success"
                  class="w-4 h-4 flex-shrink-0"
                  style="color: #00D4AA"
                />
                <CircleX v-else class="w-4 h-4 flex-shrink-0" style="color: #FF4757" />
                <span v-if="!processingSession?.done" class="truncate">
                  Processing — step {{ liveStepNumber }} of {{ totalSteps }}
                </span>
                <span v-else-if="processingSession?.success" class="truncate">Processing complete</span>
                <span v-else class="truncate">Processing failed</span>
              </span>
              <ChevronUp v-if="stepsPanelOpen" class="w-4 h-4 flex-shrink-0" style="color: #96EEF2" />
              <ChevronDown v-else class="w-4 h-4 flex-shrink-0" style="color: #96EEF2" />
            </button>

            <div v-if="stepsPanelOpen" class="px-4 pb-4 space-y-3">
              <ul class="space-y-1.5">
                <li
                  v-for="step in liveSteps"
                  :key="step.key"
                  class="flex items-start gap-2"
                >
                  <CircleCheck
                    v-if="step.status === 'done'"
                    class="w-4 h-4 flex-shrink-0 mt-0.5"
                    style="color: #00D4AA"
                  />
                  <CircleMinus
                    v-else-if="step.status === 'skipped'"
                    class="w-4 h-4 flex-shrink-0 mt-0.5"
                    style="color: #96EEF2; opacity: 0.55"
                  />
                  <CircleX
                    v-else-if="step.status === 'failed'"
                    class="w-4 h-4 flex-shrink-0 mt-0.5"
                    style="color: #FF4757"
                  />
                  <Loader2
                    v-else-if="step.status === 'running'"
                    class="w-4 h-4 flex-shrink-0 mt-0.5 animate-spin"
                    style="color: #FCD869"
                  />
                  <Circle
                    v-else
                    class="w-4 h-4 flex-shrink-0 mt-0.5"
                    style="color: #41B9C3; opacity: 0.45"
                  />
                  <div class="min-w-0">
                    <p
                      class="text-sm break-words"
                      :style="{ color: '#96EEF2', opacity: step.status === 'pending' ? 0.6 : 1 }"
                    >
                      {{ step.label }}
                      <span v-if="step.status === 'skipped'" class="text-xs ml-1 opacity-75">(skipped)</span>
                    </p>
                    <p
                      v-if="step.detail"
                      class="text-xs break-words"
                      style="color: #96EEF2; opacity: 0.7"
                    >
                      {{ step.detail }}
                    </p>
                  </div>
                </li>
              </ul>

              <div
                v-if="processingSession?.done && processingSession?.safe_to_remove_usb"
                class="rounded-lg px-3 py-2 flex items-center gap-2 text-sm"
                style="background-color: rgba(0, 212, 170, 0.15); border: 1px solid rgba(0, 212, 170, 0.4); color: #00D4AA"
              >
                <Usb class="w-4 h-4 flex-shrink-0" />
                All files are written — the USB stick is safe to remove.
              </div>

              <div
                v-if="processingSession?.success && processingSession?.saved_to === 'internal'"
                class="rounded-lg px-3 py-2 flex items-start gap-2 text-sm break-words"
                style="background-color: rgba(255, 193, 7, 0.12); border: 1px solid rgba(255, 193, 7, 0.4); color: #FFC107"
              >
                <AlertTriangle class="w-4 h-4 flex-shrink-0 mt-0.5" />
                No flash drive, so the dive was saved on the vehicle at
                {{ processingSession?.output_dir }}. Insert a flash drive and process
                it again to move it there.
              </div>

              <div
                v-if="processingSession?.done && !processingSession?.success"
                class="rounded-lg px-3 py-2 flex items-start gap-2 text-sm break-words"
                style="background-color: rgba(221, 44, 29, 0.15); border: 1px solid rgba(221, 44, 29, 0.4); color: #FF4757"
              >
                <AlertTriangle class="w-4 h-4 flex-shrink-0 mt-0.5" />
                {{ processingSession?.error || 'Processing failed. Please try again.' }}
              </div>

              <div
                v-if="processingLines.length > 0"
                :ref="setProcessingLogEl"
                class="rounded-lg px-3 py-2 overflow-y-auto text-xs leading-relaxed"
                style="background-color: rgba(0, 0, 0, 0.4); border: 1px solid rgba(65, 185, 195, 0.15); max-height: 160px; color: #B9D7DA; font-family: 'JetBrains Mono', 'Fira Code', monospace"
              >
                <div v-for="(line, i) in processingLines" :key="i">{{ line }}</div>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- Delete Confirmation Modal -->
    <Teleport to="body">
      <div
        v-if="selectedMission !== null"
        class="fixed inset-0 z-50 flex items-center justify-center p-4"
        style="background-color: rgba(0, 0, 0, 0.7)"
        @click.self="selectedMission = null"
      >
        <div
          class="rounded-xl p-6 max-w-md w-full border shadow-2xl"
          style="background-color: #0E2446; border-color: #DD2C1D"
          @click.stop
        >
          <div class="flex items-start gap-4 mb-4">
            <div class="p-3 rounded-lg" style="background-color: rgba(221, 44, 29, 0.2)">
              <AlertTriangle class="w-6 h-6" style="color: #DD2C1D" />
            </div>
            <div class="flex-1">
              <h3 class="text-white text-xl mb-2">Delete Dive?</h3>
              <p style="color: #96EEF2" class="text-sm mb-2">
                Are you sure you want to delete this dive? This action cannot be undone.
              </p>
              <div class="rounded p-3 mt-3" style="background-color: rgba(65, 185, 195, 0.1)">
                <p class="text-white font-semibold mb-1">
                  {{ previousMissions.find((m: DisplayMission) => m.id === selectedMission)?.name }}
                </p>
                <p style="color: #96EEF2" class="text-xs">
                  {{ previousMissions.find((m: DisplayMission) => m.id === selectedMission)?.images }} images,
                  {{ previousMissions.find((m: DisplayMission) => m.id === selectedMission)?.videos }} videos
                </p>
              </div>
            </div>
          </div>

          <div class="flex gap-3 mt-6">
            <button
              @click="selectedMission = null"
              class="flex-1 px-4 py-2 rounded-lg transition-all hover:opacity-80"
              style="background-color: rgba(65, 185, 195, 0.3); border: 1px solid #41B9C3; color: #96EEF2"
            >
              Cancel
            </button>
            <button
              @click="handleDeleteMission"
              :disabled="isDeleting"
              class="flex-1 px-4 py-2 rounded-lg transition-all hover:opacity-90 flex items-center justify-center gap-2"
              style="background-color: #DD2C1D; color: white"
            >
              <Trash2 class="w-4 h-4" />
              {{ isDeleting ? 'Deleting...' : 'Delete Dive' }}
            </button>
          </div>
        </div>
      </div>
    </Teleport>
  </div>
</template>
