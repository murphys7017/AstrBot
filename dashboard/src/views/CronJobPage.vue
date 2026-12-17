<template>
  <div class="dashboard-page cron-page" :class="{ 'is-dark': isDark }">
    <v-container fluid class="dashboard-shell pa-4 pa-md-6">
      <div class="dashboard-header">
        <div class="dashboard-header-main">
          <div class="d-flex align-center flex-wrap" style="gap: 8px;">
            <h1 class="dashboard-title">{{ tm('page.title') }}</h1>
            <v-chip size="x-small" color="orange-darken-2" variant="tonal" label>
              {{ tm('page.beta') }}
            </v-chip>
          </div>
          <p class="dashboard-subtitle">
            {{ tm('page.subtitle') }}
          </p>
        </div>

        <div class="dashboard-header-actions">
          <v-btn variant="text" color="primary" :loading="loading" prepend-icon="mdi-refresh" @click="loadJobs">
            {{ tm('actions.refresh') }}
          </v-btn>
          <v-btn variant="tonal" color="primary" prepend-icon="mdi-plus" @click="openCreate">
            {{ tm('actions.create') }}
          </v-btn>
        </div>
      </div>

      <div class="dashboard-section-head">
        <div>
          <div class="dashboard-section-title">{{ tm('section.platforms.title') }}</div>
          <div class="dashboard-section-subtitle">
            {{
              proactivePlatforms.length
                ? tm('page.proactive.supported', { platforms: proactivePlatformText })
                : tm('page.proactive.unsupported')
            }}
          </div>
        </div>
      </div>

      <section v-if="proactivePlatforms.length" class="platform-section">
        <div class="platform-chip-wrap">
          <v-chip
            v-for="platform in proactivePlatforms"
            :key="platform.id"
            size="small"
            variant="tonal"
            color="primary"
          >
            {{ platform.display_name || platform.name }} · {{ platform.id }}
          </v-chip>
        </div>
      </section>
      <div v-else class="dashboard-empty platform-empty">
        {{ tm('page.proactive.unsupported') }}
      </div>

      <div class="dashboard-section-head">
        <div>
          <div class="dashboard-section-title">{{ tm('table.title') }}</div>
          <div class="dashboard-section-subtitle">{{ tm('table.subtitle') }}</div>
        </div>
      </div>

      <section class="task-surface">
        <div class="task-filter-bar">
          <v-text-field
            v-model="taskSearch"
            :label="tm('filters.search')"
            prepend-inner-icon="mdi-magnify"
            variant="outlined"
            density="compact"
            clearable
            hide-details
          />
          <v-select
            v-model="selectedSession"
            :items="sessionOptions"
            item-title="title"
            item-value="value"
            :label="tm('filters.session')"
            variant="outlined"
            density="compact"
            hide-details
          />
        </div>
        <div v-if="loading && !jobs.length" class="state-panel">
          <v-progress-circular indeterminate size="22" width="2" color="primary" />
          <span>{{ tm('actions.refresh') }}...</span>
        </div>

        <div v-else-if="!jobs.length" class="state-panel">
          <v-icon size="20" color="primary">mdi-calendar-blank-outline</v-icon>
          <span>{{ tm('table.empty') }}</span>
        </div>

        <div v-else-if="!sortedJobs.length" class="state-panel">
          <v-icon size="20" color="primary">mdi-file-search-outline</v-icon>
          <span>{{ tm('filters.noMatches') }}</span>
        </div>
        <div v-else class="task-table-wrap">
          <table class="task-table">
            <colgroup>
              <col class="col-name" />
              <col class="col-type" />
              <col class="col-cron" />
              <col class="col-session" />
              <col class="col-next-run" />
              <col class="col-last-run" />
              <col class="col-actions" />
            </colgroup>
            <thead>
              <tr>
                <th>{{ tm('table.headers.name') }}</th>
                <th>{{ tm('table.headers.type') }}</th>
                <th>{{ tm('table.headers.cron') }}</th>
                <th>{{ tm('table.headers.session') }}</th>
                <th>{{ tm('table.headers.nextRun') }}</th>
                <th>{{ tm('table.headers.lastRun') }}</th>
                <th class="actions-col">{{ tm('table.headers.actions') }}</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="item in sortedJobs" :key="item.job_id">
                <td class="name-col">
                  <div class="task-name">{{ item.name || tm('table.notAvailable') }}</div>
                  <div class="task-subline">{{ item.description || item.job_id }}</div>
                </td>
                <td>
                  <v-chip size="small" :color="item.run_once ? 'orange' : 'primary'" variant="tonal">
                    {{ jobTypeLabel(item) }}
                  </v-chip>
                </td>
                <td>
                  <div class="task-text">{{ scheduleLabel(item) }}</div>
                  <div class="task-subline">{{ scheduleMeta(item) }}</div>
                </td>
                <td>
                  <div class="task-session">{{ item.session || tm('table.notAvailable') }}</div>
                </td>
                <td>
                  <div class="task-text">{{ formatTime(item.next_run_time) }}</div>
                </td>
                <td>
                  <div class="task-text">{{ formatTime(item.last_run_at) }}</div>
                  <div class="task-subline">{{ tm('table.execution') }}: {{ executionLabel(item.status) }}</div>
                  <div class="task-subline">{{ tm('table.delivery') }}: {{ deliveryLabel(item.delivery_status) }}</div>
                  <div v-if="item.last_error" class="task-error">{{ item.last_error }}</div>
                </td>
                <td class="actions-col">
                  <div class="table-actions">
                    <div class="table-actions-toggle">
                      <v-switch
                        v-model="item.enabled"
                        inset
                        density="compact"
                        hide-details
                        color="primary"
                        class="table-actions-switch mt-0"
                        @change="toggleJob(item)"
                      />
                    </div>
                    <div class="table-actions-buttons">
                      <v-btn
                        size="small"
                        variant="text"
                        color="primary"
                        prepend-icon="mdi-play-circle-outline"
                        :loading="runningJobIds.has(item.job_id)"
                        @click="runJobNow(item)"
                      >
                        {{ tm('actions.runNow') }}
                      </v-btn>
                      <v-btn
                        v-if="item.job_type === 'active_agent'"
                        size="small"
                        variant="text"
                        color="primary"
                        @click="openEdit(item)"
                      >
                        {{ tm('actions.edit') }}
                      </v-btn>
                      <v-btn size="small" variant="text" color="error" @click="deleteJob(item)">
                        {{ tm('actions.delete') }}
                      </v-btn>
                    </div>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <v-snackbar v-model="snackbar.show" :color="snackbar.color" timeout="2600">
        {{ snackbar.message }}
      </v-snackbar>

      <v-dialog v-model="createDialog" max-width="640">
        <v-card class="dashboard-dialog-card">
          <v-card-title class="text-h6 pt-5 px-5">{{ dialogTitle }}</v-card-title>
          <v-card-subtitle class="px-5 text-body-2 text-medium-emphasis">
            {{ tm('form.chatHint') }}
          </v-card-subtitle>
          <v-card-text class="px-5 pb-2">
            <div class="dashboard-form-grid dashboard-form-grid--single">
              <v-select
                v-model="newJob.schedule_mode"
                :items="scheduleModeOptions"
                item-title="title"
                item-value="value"
                :label="tm('form.scheduleMode')"
                variant="outlined"
                density="comfortable"
              />
              <v-text-field v-model="newJob.name" :label="tm('form.name')" variant="outlined" density="comfortable" />
              <v-text-field v-model="newJob.note" :label="tm('form.note')" variant="outlined" density="comfortable" />
              <v-text-field
                v-if="newJob.schedule_mode === 'cron'"
                v-model="newJob.cron_expression"
                :label="tm('form.cron')"
                :placeholder="tm('form.cronPlaceholder')"
                variant="outlined"
                density="comfortable"
              />
              <v-text-field
                v-else-if="newJob.schedule_mode === 'once'"
                v-model="newJob.run_at"
                :label="tm('form.runAt')"
                type="datetime-local"
                variant="outlined"
                density="comfortable"
              />
              <div v-else-if="newJob.schedule_mode === 'interval'" class="schedule-inline-fields">
                <v-text-field
                  v-model.number="newJob.interval_value"
                  :label="tm('form.intervalEvery')"
                  type="number"
                  min="1"
                  variant="outlined"
                  density="comfortable"
                />
                <v-select
                  v-model="newJob.interval_unit"
                  :items="intervalUnitOptions"
                  item-title="title"
                  item-value="value"
                  :label="tm('form.intervalUnit')"
                  variant="outlined"
                  density="comfortable"
                />
              </div>
              <v-text-field
                v-else-if="newJob.schedule_mode === 'daily'"
                v-model="newJob.daily_time"
                :label="tm('form.dailyTime')"
                type="time"
                variant="outlined"
                density="comfortable"
              />
              <div v-else-if="newJob.schedule_mode === 'weekly'" class="schedule-inline-fields">
                <v-select
                  v-model="newJob.weekly_day"
                  :items="weekdayOptions"
                  item-title="title"
                  item-value="value"
                  :label="tm('form.weeklyDay')"
                  variant="outlined"
                  density="comfortable"
                />
                <v-text-field
                  v-model="newJob.weekly_time"
                  :label="tm('form.weeklyTime')"
                  type="time"
                  variant="outlined"
                  density="comfortable"
                />
              </div>
              <div v-else-if="newJob.schedule_mode === 'monthly'" class="schedule-inline-fields">
                <v-text-field
                  v-model.number="newJob.monthly_day"
                  :label="tm('form.monthlyDay')"
                  type="number"
                  min="1"
                  max="31"
                  step="1"
                  variant="outlined"
                  density="comfortable"
                />
                <v-text-field
                  v-model="newJob.monthly_time"
                  :label="tm('form.monthlyTime')"
                  type="time"
                  variant="outlined"
                  density="comfortable"
                />
              </div>
              <v-text-field v-model="newJob.session" :label="tm('form.session')" variant="outlined" density="comfortable" />
              <v-text-field v-model="newJob.timezone" :label="tm('form.timezone')" variant="outlined" density="comfortable" />
              <v-switch
                v-model="newJob.enabled"
                :label="tm('form.enabled')"
                inset
                color="primary"
                hide-details
              />
            </div>
          </v-card-text>
          <v-card-actions class="justify-end px-5 pb-5">
            <v-btn variant="text" @click="createDialog = false">{{ tm('actions.cancel') }}</v-btn>
            <v-btn variant="tonal" color="primary" :loading="creating" @click="submitJob">
              {{ dialogSubmitText }}
            </v-btn>
          </v-card-actions>
        </v-card>
      </v-dialog>
    </v-container>
  </div>
</template>

<script setup lang="ts">
import axios from 'axios'
import { computed, onMounted, ref } from 'vue'
import { useTheme } from 'vuetify'
import { useModuleI18n } from '@/i18n/composables'

const { tm } = useModuleI18n('features/cron')
const theme = useTheme()

const isDark = computed(() => theme.global.current.value.dark)
const loading = ref(false)
const jobs = ref<any[]>([])
const proactivePlatforms = ref<{ id: string; name: string; display_name?: string }[]>([])
const createDialog = ref(false)
const creating = ref(false)
const editingJobId = ref('')
const runningJobIds = ref(new Set<string>())
type ScheduleMode = 'once' | 'interval' | 'daily' | 'weekly' | 'monthly' | 'cron'
const intervalUnitSeconds = { minutes: 60, hours: 3600, days: 86400 } as const
const scheduleModeOptions = computed(() => [
  { title: tm('form.scheduleModes.once'), value: 'once' },
  { title: tm('form.scheduleModes.interval'), value: 'interval' },
  { title: tm('form.scheduleModes.daily'), value: 'daily' },
  { title: tm('form.scheduleModes.weekly'), value: 'weekly' },
  { title: tm('form.scheduleModes.monthly'), value: 'monthly' },
  { title: tm('form.scheduleModes.cron'), value: 'cron' },
])
const intervalUnitOptions = computed(() => [
  { title: tm('form.intervalUnits.minutes'), value: 'minutes' },
  { title: tm('form.intervalUnits.hours'), value: 'hours' },
  { title: tm('form.intervalUnits.days'), value: 'days' }
])
const weekdayOptions = computed(() => [
  { title: tm('form.weekdays.sunday'), value: 0 },
  { title: tm('form.weekdays.monday'), value: 1 },
  { title: tm('form.weekdays.tuesday'), value: 2 },
  { title: tm('form.weekdays.wednesday'), value: 3 },
  { title: tm('form.weekdays.thursday'), value: 4 },
  { title: tm('form.weekdays.friday'), value: 5 },
  { title: tm('form.weekdays.saturday'), value: 6 }
])
const taskSearch = ref('')
const selectedSession = ref('')
const sessionOptions = computed(() => [
  { title: tm('filters.allSessions'), value: '' },
  ...[...new Set(jobs.value.map((job) => String(job.session || '').trim()).filter(Boolean))]
    .sort()
    .map((session) => ({ title: session, value: session })),
  ...(jobs.value.some((job) => !String(job.session || '').trim())
    ? [{ title: tm('filters.noSession'), value: '__no_session__' }]
    : [])
])
const filteredJobs = computed(() => {
  const query = taskSearch.value.trim().toLowerCase()
  return jobs.value.filter((job) => {
    const session = String(job.session || '').trim()
    if (selectedSession.value === '__no_session__' && session) return false
    if (selectedSession.value && selectedSession.value !== '__no_session__' && session !== selectedSession.value) return false
    if (!query) return true
    return [job.name, job.note, job.description, session]
      .some((value) => String(value || '').toLowerCase().includes(query))
  })
})
let originalPayload: Record<string, unknown> = {}
const newJob = ref({
  schedule_mode: 'once' as ScheduleMode,
  name: '',
  note: '',
  cron_expression: '',
  run_at: '',
  interval_value: 1,
  interval_unit: 'hours' as keyof typeof intervalUnitSeconds,
  daily_time: '09:00',
  weekly_day: 1,
  weekly_time: '09:00',
  monthly_day: 1,
  monthly_time: '09:00',
  session: '',
  timezone: '',
  enabled: true
})

const snackbar = ref({ show: false, message: '', color: 'success' })

const proactivePlatformText = computed(() =>
  proactivePlatforms.value.map((p) => `${p.display_name || p.name}(${p.id})`).join(' / ')
)

const sortedJobs = computed(() =>
  [...filteredJobs.value].sort((a, b) => {
    if (a.enabled !== b.enabled) {
      return a.enabled ? -1 : 1
    }

    const nextA = parseTimeValue(a.next_run_time ?? a.run_at)
    const nextB = parseTimeValue(b.next_run_time ?? b.run_at)

    if (nextA !== nextB) {
      if (!nextA) return 1
      if (!nextB) return -1
      return nextA - nextB
    }

    return String(a.name || '').localeCompare(String(b.name || ''))
  })
)

const isEditing = computed(() => !!editingJobId.value)
const dialogTitle = computed(() => tm(isEditing.value ? 'form.editTitle' : 'form.title'))
const dialogSubmitText = computed(() => tm(isEditing.value ? 'actions.save' : 'actions.submit'))

function toast(message: string, color: 'success' | 'error' | 'warning' = 'success') {
  snackbar.value = { show: true, message, color }
}

function parseTimeValue(value: any): number {
  if (!value) return 0
  const ts = new Date(value).getTime()
  return Number.isNaN(ts) ? 0 : ts
}

function formatTime(val: any): string {
  if (!val) return tm('table.notAvailable')
  try {
    return new Date(val).toLocaleString()
  } catch {
    return String(val)
  }
}

function jobTypeLabel(item: any): string {
  if (item.run_once) return tm('table.type.once')
  const type = item.job_type || 'active_agent'
  const map: Record<string, string> = {
    active_agent: tm('table.type.activeAgent'),
    workflow: tm('table.type.workflow')
  }
  return map[type] || tm('table.type.unknown', { type })
}

function executionLabel(status: string | undefined): string {
  const known = ['scheduled', 'running', 'completed', 'completed_without_delivery', 'failed', 'cancelled', 'missed']
  return status && known.includes(status) ? tm(`executionStatus.${status}`) : tm('table.notAvailable')
}

function deliveryLabel(status: string | undefined): string {
  const known = ['confirmed', 'unconfirmed', 'not_required', 'unknown']
  return status && known.includes(status) ? tm(`deliveryStatus.${status}`) : tm('table.notAvailable')
}

function scheduleLabel(item: any): string {
  if (item.run_once) {
    return formatTime(item.run_at)
  }
  if (item.interval_seconds) {
    return tm('table.fixedInterval', { interval: formatInterval(item.interval_seconds) })
  }
  return item.cron_expression || tm('table.notAvailable')
}

function formatInterval(seconds: number): string {
  const unit = seconds % 86400 === 0 ? 'days' : seconds % 3600 === 0 ? 'hours' : 'minutes'
  const amount = seconds / intervalUnitSeconds[unit]
  return `${amount} ${tm(`form.intervalUnits.${unit}`)}`
}

function scheduleMeta(item: any): string {
  if (item.run_once) {
    return tm('table.type.once')
  }
  if (item.interval_seconds) return tm('table.type.interval')
  return item.timezone || tm('table.timezoneLocal')
}

async function loadJobs() {
  loading.value = true
  try {
    const res = await axios.get('/api/cron/jobs')
    if (res.data.status === 'ok') {
      const data = Array.isArray(res.data.data) ? res.data.data : []
      jobs.value = data.map((job: any) => ({
        ...job,
        session: job?.payload?.session || job?.session || ''
      }))
    } else {
      toast(res.data.message || tm('messages.loadFailed'), 'error')
    }
  } catch (e: any) {
    toast(e?.response?.data?.message || tm('messages.loadFailed'), 'error')
  } finally {
    loading.value = false
  }
}

async function loadPlatforms() {
  try {
    const res = await axios.get('/api/platform/stats')
    if (res.data.status === 'ok' && Array.isArray(res.data.data?.platforms)) {
      proactivePlatforms.value = res.data.data.platforms
        .filter((p: any) => p?.meta?.support_proactive_message)
        .map((p: any) => ({
          id: p?.id || p?.meta?.id || 'unknown',
          name: p?.meta?.name || p?.type || '',
          display_name: p?.meta?.display_name || p?.display_name
        }))
    }
  } catch {
    // Ignore platform fetch failures and keep the fallback state.
  }
}

async function toggleJob(job: any) {
  try {
    const res = await axios.patch(`/api/cron/jobs/${job.job_id}`, { enabled: job.enabled })
    if (res.data.status !== 'ok') {
      toast(res.data.message || tm('messages.updateFailed'), 'error')
      await loadJobs()
    }
  } catch (e: any) {
    toast(e?.response?.data?.message || tm('messages.updateFailed'), 'error')
    await loadJobs()
  }
}

async function deleteJob(job: any) {
  try {
    const res = await axios.delete(`/api/cron/jobs/${job.job_id}`)
    if (res.data.status === 'ok') {
      toast(tm('messages.deleteSuccess'))
      jobs.value = jobs.value.filter((item) => item.job_id !== job.job_id)
    } else {
      toast(res.data.message || tm('messages.deleteFailed'), 'error')
    }
  } catch (e: any) {
    toast(e?.response?.data?.message || tm('messages.deleteFailed'), 'error')
  }
}

async function runJobNow(job: any) {
  const jobId = String(job.job_id || '')
  if (!jobId || runningJobIds.value.has(jobId)) return

  runningJobIds.value = new Set([...runningJobIds.value, jobId])
  try {
    const res = await axios.post(`/api/cron/jobs/${jobId}/run`)
    if (res.data.status === 'ok') {
      toast(tm('messages.runStarted'))
      await loadJobs()
    } else {
      toast(res.data.message || tm('messages.runFailed'), 'error')
    }
  } catch (e: any) {
    toast(e?.response?.data?.message || tm('messages.runFailed'), 'error')
  } finally {
    const next = new Set(runningJobIds.value)
    next.delete(jobId)
    runningJobIds.value = next
  }
}

function openCreate() {
  editingJobId.value = ''
  resetNewJob()
  createDialog.value = true
}

function toDatetimeLocalValue(value: any): string {
  if (!value) return ''
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return ''
  const offset = date.getTimezoneOffset()
  const local = new Date(date.getTime() - offset * 60_000)
  return local.toISOString().slice(0, 16)
}

function toIsoDatetime(value: string): string {
  if (!value) return ''
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : date.toISOString()
}

function resetNewJob() {
  newJob.value = {
    schedule_mode: 'once',
    name: '',
    note: '',
    cron_expression: '',
    run_at: '',
    interval_value: 1,
    interval_unit: 'hours',
    daily_time: '09:00',
    weekly_day: 1,
    weekly_time: '09:00',
    monthly_day: 1,
    monthly_time: '09:00',
    session: '',
    timezone: '',
    enabled: true
  }
}

function parseTime(value: string): { hour: number; minute: number } | null {
  const match = /^(\d{2}):(\d{2})$/.exec(value || '')
  if (!match) return null
  const hour = Number(match[1])
  const minute = Number(match[2])
  return hour <= 23 && minute <= 59 ? { hour, minute } : null
}

function buildCronExpression(): string {
  const mode = newJob.value.schedule_mode
  const selectedTime =
    mode === 'daily' ? newJob.value.daily_time :
      mode === 'weekly' ? newJob.value.weekly_time :
        mode === 'monthly' ? newJob.value.monthly_time : ''
  if (selectedTime) {
    const time = parseTime(selectedTime)
    if (!time) return ''
    if (mode === 'daily') return `${time.minute} ${time.hour} * * *`
    if (mode === 'weekly') return `${time.minute} ${time.hour} * * ${newJob.value.weekly_day}`
    const day = Number(newJob.value.monthly_day)
    if (!Number.isInteger(day) || day < 1 || day > 31) return ''
    return `${time.minute} ${time.hour} ${day} * *`
  }
  return newJob.value.cron_expression.trim()
}

function readSchedule(job: any) {
  const fallback = {
    schedule_mode: 'cron' as ScheduleMode,
    cron_expression: job.cron_expression || '',
    interval_value: 1,
    interval_unit: 'hours' as keyof typeof intervalUnitSeconds,
    daily_time: '09:00',
    weekly_day: 1,
    weekly_time: '09:00',
    monthly_day: 1,
    monthly_time: '09:00'
  }
  if (job.run_once) return { ...fallback, schedule_mode: 'once' as ScheduleMode }
  if (job.interval_seconds != null) {
    const seconds = Number(job.interval_seconds)
    const unit: keyof typeof intervalUnitSeconds = seconds % 86400 === 0
      ? 'days'
      : seconds % 3600 === 0
        ? 'hours'
        : 'minutes'
    return {
      ...fallback,
      schedule_mode: 'interval' as ScheduleMode,
      interval_value: seconds / intervalUnitSeconds[unit],
      interval_unit: unit
    }
  }
  const parts = String(job.cron_expression || '').trim().split(/\s+/)
  if (parts.length !== 5) return fallback
  const [minute, hour, day, month, weekday] = parts
  const minuteNumber = Number(minute)
  const hourNumber = Number(hour)
  if (!Number.isInteger(minuteNumber) || minuteNumber > 59 || !Number.isInteger(hourNumber) || hourNumber > 23) return fallback
  const time = `${String(hourNumber).padStart(2, '0')}:${String(minuteNumber).padStart(2, '0')}`
  if (day === '*' && month === '*' && weekday === '*') {
    return { ...fallback, schedule_mode: 'daily' as ScheduleMode, daily_time: time }
  }
  if (day === '*' && month === '*' && /^[0-6]$/.test(weekday)) {
    return {
      ...fallback,
      schedule_mode: 'weekly' as ScheduleMode,
      weekly_day: Number(weekday),
      weekly_time: time
    }
  }
  if (/^(?:[1-9]|[12]\d|3[01])$/.test(day) && month === '*' && weekday === '*') {
    return { ...fallback, schedule_mode: 'monthly' as ScheduleMode, monthly_day: Number(day), monthly_time: time }
  }
  return fallback
}

function openEdit(job: any) {
  editingJobId.value = job.job_id
  const seconds = Number(job.interval_seconds || 3600)
  const unit = seconds % 86400 === 0 ? 'days' : seconds % 3600 === 0 ? 'hours' : 'minutes'
  const divisor = intervalUnitSeconds[unit]
  const schedule = readSchedule(job)
  newJob.value = {
    ...schedule,
    name: job.name || '',
    note: job.note || job.description || '',
    run_at: toDatetimeLocalValue(job.run_at),
    interval_value: schedule.schedule_mode === 'interval' ? seconds / divisor : schedule.interval_value,
    interval_unit: schedule.schedule_mode === 'interval' ? unit : schedule.interval_unit,
    session: job.session || job?.payload?.session || '',
    timezone: job.timezone || '',
    enabled: job.enabled !== false
  }
  originalPayload = buildPayload()
  createDialog.value = true
}

function buildPayload() {
  const isOnce = newJob.value.schedule_mode === 'once'
  const isInterval = newJob.value.schedule_mode === 'interval'
  return {
    name: newJob.value.name,
    note: newJob.value.note,
    run_once: isOnce,
    cron_expression: isInterval || isOnce ? null : buildCronExpression(),
    run_at: isOnce ? toIsoDatetime(newJob.value.run_at) : null,
    interval_seconds: isInterval
      ? Number(newJob.value.interval_value) * intervalUnitSeconds[newJob.value.interval_unit]
      : null,
    session: newJob.value.session,
    timezone: newJob.value.timezone,
    enabled: newJob.value.enabled
  }
}

function validateSchedule(): boolean {
  const mode = newJob.value.schedule_mode
  if (mode === 'once' && !newJob.value.run_at) {
    toast(tm('messages.runAtRequired'), 'warning')
    return false
  }
  if (mode === 'interval') {
    const amount = Number(newJob.value.interval_value)
    const seconds = amount * intervalUnitSeconds[newJob.value.interval_unit]
    if (!Number.isInteger(amount) || amount < 1 || !Number.isSafeInteger(seconds) || seconds > 2147483647) {
      toast(tm('messages.intervalRequired'), 'warning')
      return false
    }
  }
  if (mode === 'daily' && !parseTime(newJob.value.daily_time)) {
    toast(tm('messages.dailyTimeRequired'), 'warning')
    return false
  }
  if (mode === 'weekly') {
    const day = Number(newJob.value.weekly_day)
    if (!parseTime(newJob.value.weekly_time) || !Number.isInteger(day) || day < 0 || day > 6) {
      toast(tm('messages.weeklyTimeRequired'), 'warning')
      return false
    }
  }
  if (mode === 'monthly') {
    const day = Number(newJob.value.monthly_day)
    if (!parseTime(newJob.value.monthly_time) || !Number.isInteger(day) || day < 1 || day > 31) {
      toast(tm('messages.monthlyTimeRequired'), 'warning')
      return false
    }
  }
  if (mode === 'cron' && !buildCronExpression()) {
    toast(tm('messages.cronRequired'), 'warning')
    return false
  }
  return true
}

async function createJob() {
  if (!newJob.value.note) {
    toast(tm('messages.noteRequired'), 'warning')
    return
  }
  if (!validateSchedule()) return

  creating.value = true
  try {
    const payload = buildPayload()
    const res = await axios.post('/api/cron/jobs', payload)
    if (res.data.status === 'ok') {
      toast(tm('messages.createSuccess'))
      createDialog.value = false
      editingJobId.value = ''
      resetNewJob()
      await loadJobs()
    } else {
      toast(res.data.message || tm('messages.createFailed'), 'error')
    }
  } catch (e: any) {
    toast(e?.response?.data?.message || tm('messages.createFailed'), 'error')
  } finally {
    creating.value = false
  }
}

async function updateJob() {
  if (!editingJobId.value) {
    return
  }
  if (!newJob.value.note) {
    toast(tm('messages.noteRequired'), 'warning')
    return
  }
  if (!validateSchedule()) return

  creating.value = true
  try {
    const nextPayload = buildPayload()
    const payload = Object.fromEntries(
      Object.entries(nextPayload).filter(([key, value]) => value !== originalPayload[key])
    )
    const res = await axios.patch(`/api/cron/jobs/${editingJobId.value}`, payload)
    if (res.data.status === 'ok') {
      toast(tm('messages.updateSuccess'))
      createDialog.value = false
      editingJobId.value = ''
      resetNewJob()
      await loadJobs()
    } else {
      toast(res.data.message || tm('messages.updateFailed'), 'error')
    }
  } catch (e: any) {
    toast(e?.response?.data?.message || tm('messages.updateFailed'), 'error')
  } finally {
    creating.value = false
  }
}

async function submitJob() {
  if (isEditing.value) {
    await updateJob()
    return
  }
  await createJob()
}

onMounted(() => {
  loadJobs()
  loadPlatforms()
})
</script>

<style scoped>
@import '@/styles/dashboard-shell.css';

.cron-page {
  padding-bottom: 40px;
}

.task-surface {
  min-width: 0;
}

.task-filter-bar {
  display: grid;
  grid-template-columns: minmax(0, 1.2fr) minmax(220px, 0.8fr);
  gap: 12px;
  padding: 16px;
  border: 1px solid var(--dashboard-border);
  border-bottom: 0;
  border-radius: 8px 8px 0 0;
  background: var(--dashboard-surface);
}

.platform-section {
  margin-bottom: 24px;
}

.platform-chip-wrap {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.platform-empty {
  margin-bottom: 24px;
}

.schedule-inline-fields {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  gap: 12px;
}

.task-table-wrap {
  border: 1px solid var(--dashboard-border);
  border-radius: 14px;
  overflow: auto;
  background: var(--dashboard-surface);
}

.task-table {
  width: 100%;
  min-width: 1120px;
  border-collapse: collapse;
}

.task-table .col-name {
  width: 220px;
}

.task-table .col-type {
  width: 120px;
}

.task-table .col-cron {
  width: 260px;
}

.task-table .col-session {
  width: 340px;
}

.task-table .col-next-run,
.task-table .col-last-run {
  width: 180px;
}

.task-table .col-actions {
  width: 220px;
}

.task-table th {
  padding: 14px 16px;
  text-align: left;
  background: rgba(var(--v-theme-primary), 0.04);
  color: var(--dashboard-muted);
  font-size: 12px;
  font-weight: 600;
  letter-spacing: 0.04em;
  text-transform: uppercase;
  border-bottom: 1px solid var(--dashboard-border);
  white-space: nowrap;
}

.task-table td {
  padding: 16px;
  vertical-align: top;
  border-bottom: 1px solid var(--dashboard-border);
}

.task-table tbody tr:last-child td {
  border-bottom: 0;
}

.name-col {
  min-width: 220px;
}

.task-name,
.task-text {
  color: var(--dashboard-text);
  font-size: 14px;
  line-height: 1.5;
}

.task-name {
  font-weight: 600;
}

.task-subline {
  margin-top: 6px;
  color: var(--dashboard-muted);
  font-size: 12px;
  line-height: 1.5;
  overflow-wrap: anywhere;
}

.task-error {
  margin-top: 6px;
  color: rgb(var(--v-theme-error));
  font-size: 12px;
  line-height: 1.5;
  overflow-wrap: anywhere;
}

.task-session {
  max-width: 340px;
  color: var(--dashboard-text);
  font-size: 14px;
  line-height: 1.55;
  overflow-wrap: anywhere;
}

.actions-col {
  width: 220px;
}

.table-actions {
  display: grid;
  gap: 10px;
  justify-items: start;
  min-width: 190px;
}

.table-actions-toggle {
  display: flex;
  align-items: center;
}

.table-actions-switch {
  flex: 0 0 auto;
}

.cron-page :deep(.table-actions-switch .v-selection-control) {
  min-width: auto;
}

.table-actions-buttons {
  display: flex;
  align-items: center;
  justify-content: flex-start;
  gap: 10px;
}

.state-panel {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 12px;
  min-height: 220px;
  border: 1px dashed var(--dashboard-border-strong);
  border-radius: 14px;
  color: var(--dashboard-muted);
  font-size: 14px;
}

@media (max-width: 900px) {
  .task-filter-bar {
    grid-template-columns: 1fr;
  }

  .table-actions {
    justify-items: start;
  }

  .table-actions-buttons,
  .table-actions-toggle {
    justify-content: flex-start;
  }
}
</style>
