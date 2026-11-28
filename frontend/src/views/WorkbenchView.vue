<template>
  <section class="page" :data-module="meta.key">
    <header class="page-head">
      <div>
        <h2>{{ meta.name }}</h2>
        <p class="page-desc">{{ meta.desc }}</p>
      </div>
      <div class="page-actions">
        <button class="btn primary" data-testid="open-create" type="button" @click="openCreate">
          登记{{ meta.entity }}
        </button>
        <button class="btn" data-testid="export" type="button" @click="exportRows">
          导出{{ meta.name }}清单
        </button>
      </div>
    </header>

    <div class="stat-row">
      <article v-for="item in stats" :key="item.label" class="stat-card">
        <span class="stat-label">{{ item.label }}</span>
        <strong class="stat-value">{{ item.value }}</strong>
      </article>
    </div>

    <p class="status-legend">
      <span v-for="item in statusSummary" :key="item.status" class="legend-item">
        {{ item.status }}：{{ item.count }}
      </span>
    </p>

    <p v-if="handoverNote" class="page-desc" data-testid="handover-note">{{ handoverNote }}</p>

    <form class="filter-bar" @submit.prevent="reload">
      <label v-for="field in filterFields" :key="field" class="filter-item">
        <span>{{ field }}</span>
        <input v-model="filters[field]" :data-testid="`filter-${field}`" :placeholder="`按${field}检索`" />
      </label>
      <button class="btn" data-testid="query" type="submit">查询</button>
      <button class="btn ghost" data-testid="reset" type="button" @click="resetFilters">重置条件</button>
    </form>

    <table class="data-table">
      <thead>
        <tr>
          <th v-for="column in meta.fields" :key="column">{{ column }}</th>
          <th>当前状态</th>
          <th>可执行动作</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="row in rows" :key="String(row.id)" :data-testid="`row-${row.id}`" :data-status="String(row.status)">
          <td v-for="column in meta.fields" :key="column">{{ row[column] ?? '—' }}</td>
          <td>{{ row.status }}</td>
          <td class="row-actions">
            <button
              v-for="action in meta.actions"
              :key="action"
              class="link"
              type="button"
              :data-testid="`action-${row.id}-${action}`"
              @click="requestAction(action, row)"
            >
              {{ action }}
            </button>
          </td>
        </tr>
        <tr v-if="!rows.length">
          <td :colspan="meta.fields.length + 2" class="empty-state">
            暂无{{ meta.name }}数据，可先登记{{ meta.entity }}
          </td>
        </tr>
      </tbody>
    </table>

    <div v-if="pendingAction" class="modal-backdrop" data-testid="action-modal">
      <form class="modal" @submit.prevent="submitAction">
        <h3>{{ pendingAction.action }}：{{ pendingAction.row[meta.fields[0]] ?? pendingAction.row.id }}</h3>
        <p v-if="pendingAction.hint" class="page-desc">{{ pendingAction.hint }}</p>
        <label v-for="field in pendingAction.fields" :key="field" class="create-field">
          <span>{{ field }}</span>
          <input
            v-model="pendingAction.values[field]"
            :data-testid="`action-${pendingAction.row.id}-field-${field}`"
            :placeholder="actionPlaceholder(field)"
          />
        </label>
        <p v-if="errorMessage" class="error-text" data-testid="action-error">{{ errorMessage }}</p>
        <div class="page-actions">
          <button class="btn" type="button" @click="pendingAction = null">取消</button>
          <button class="btn primary" data-testid="submit-action" type="submit" :disabled="acting">
            {{ acting ? '提交中…' : '提交' }}
          </button>
        </div>
      </form>
    </div>

    <div v-if="showPipeline && pipelineData" class="modal-backdrop" data-testid="pipeline-panel">
      <section class="modal">
        <h3>{{ pipelineLabels[meta.key]?.label }}</h3>
        <p v-if="!pipelineData.found" class="page-desc">没有找到对应的关联数据。</p>
        <table v-else-if="pipelineSummary.length" class="data-table">
          <thead><tr><th>字段</th><th>值</th></tr></thead>
          <tbody>
            <tr v-for="[key, value] in pipelineSummary" :key="key">
              <td>{{ key }}</td><td>{{ value }}</td>
            </tr>
          </tbody>
        </table>
        <pre v-else class="page-desc">{{ JSON.stringify(pipelineData, null, 2) }}</pre>
        <div class="page-actions">
          <button class="btn" type="button" @click="showPipeline = false">关闭</button>
        </div>
      </section>
    </div>

    <div v-if="showCreate" class="modal-backdrop" data-testid="create-modal">
      <form class="modal" @submit.prevent="submitCreate">
        <h3>登记{{ meta.entity }}</h3>
        <label v-for="field in meta.fields" :key="field" class="create-field">
          <span>{{ field }}</span>
          <input
            v-model="createValues[field]"
            :data-testid="`create-${field}`"
            :required="createRequired(field)"
            :placeholder="createHint(field)"
          />
        </label>
        <!-- 跨模块引用字段输入 -->
        <label v-for="ref in refFields" :key="ref" class="create-field">
          <span>{{ ref }}</span>
          <input v-model="createValues[ref]" :data-testid="`create-${ref}`" :placeholder="`关联${ref}`" />
        </label>
        <div class="page-actions">
          <button class="btn" type="button" @click="showCreate = false">取消</button>
          <button class="btn primary" data-testid="submit-create" type="submit" :disabled="creating">
            {{ creating ? '提交中…' : '确认登记' }}
          </button>
        </div>
      </form>
    </div>

    <footer class="page-foot">
      <span>共 {{ total }} 条{{ meta.name }}记录</span>
      <span v-if="errorMessage" class="error-text">{{ errorMessage }}</span>
    </footer>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import {
  createEntry,
  downloadEntries,
  listEntries,
  moduleMeta,
  runAction as applyAction,
} from '@/api/backend-service'
import { fetchJson } from '@/api/client'
import type { EntryRow } from '@/data/types'

const props = defineProps<{ moduleKey: string }>()
const meta = moduleMeta(props.moduleKey)
const rows = ref<EntryRow[]>([])
const total = ref(0)
const errorMessage = ref('')
const filters = ref<Record<string, string>>({})
const filterFields = meta.fields.slice(0, 3)
const showCreate = ref(false)
const creating = ref(false)
const createValues = ref<Record<string, string>>({})
const acting = ref(false)

// 需要业务参数的动作（试航时段、释放时间、关联交接单）先弹窗收集再提交。
type PendingAction = {
  action: string
  row: EntryRow
  fields: string[]
  values: Record<string, string>
  hint: string
}
const pendingAction = ref<PendingAction | null>(null)

function actionPlaceholder(field: string): string {
  if (field.endsWith('时间') || field.endsWith('开始') || field.endsWith('结束')) {
    return 'YYYY-MM-DD HH:MM'
  }
  return `填写${field}`
}

function requestAction(action: string, row: EntryRow) {
  const fields = meta.actionFields?.[action] ?? []
  if (!fields.length) {
    void runAction(action, row, {})
    return
  }
  const values = Object.fromEntries(
    fields.map((field) => [field, prefillActionField(field, row)]),
  )
  pendingAction.value = { action, row, fields, values, hint: actionHint(action, row) }
}

function prefillActionField(field: string, row: EntryRow): string {
  const existing = row[field]
  if (typeof existing === 'string' || typeof existing === 'number') return String(existing)
  if (field === '试航结束') return String(row['试航开始'] ?? '')
  return ''
}

function actionHint(action: string, row: EntryRow): string {
  if (meta.key === 'revival_handover' && action === '机务签收试航') {
    return '试航时段不能与该船已排定航次的货运时段重叠；签收后进入待调度交接。'
  }
  if (meta.key === 'revival_handover' && action === '调度交接') {
    return '实际释放时间是船交回调度、可派船的最早时间，不能早于试航结束。'
  }
  if (meta.key === 'voyage' && action === '排定航次') {
    return `关联复航交接单 ${row['复航交接单号'] || ''}，计划开航不得早于实际释放时间。`
  }
  return ''
}

// 复航交接单只必填关联船舶，其余字段由机务/调度在动作里补齐；
// 其它模块仍按原来的“所有字段必填”处理。
const optionalCreateFields: Record<string, string[]> = {
  revival_handover: ['试航开始', '试航结束', '签收人', '值班调度', '实际释放时间', '停航记录', '登记编号', '负责人', '生效版本', '备注说明'],
}

function createRequired(field: string): boolean {
  return !(optionalCreateFields[meta.key] ?? []).includes(field)
}

function createHint(field: string): string {
  if (meta.key === 'revival_handover' && field === '交接单号') return '留空自动生成 FHJD-2026-xxx'
  if (meta.key === 'revival_handover' && field === '停航记录') return '留空自动带出维保停航区间'
  return ''
}

// 跨模块引用字段（从模块配置读取）
const refFieldMap: Record<string, string[]> = {
  vessel: [],
  crew: ['vessel_id'],
  route: [],
  voyage: ['vessel_id', 'route_id'],
  lock_booking: ['voyage_id'],
  cargo_manifest: ['voyage_id'],
  load_plan: ['voyage_id', 'cargo_manifest_id'],
  fuel_supply: ['vessel_id', 'voyage_id'],
  port_berth: ['vessel_id', 'voyage_id'],
  water_gauge: ['route_id'],
  weather_alert: ['route_id'],
  cargo_damage: ['voyage_id', 'cargo_manifest_id'],
  maintenance: ['vessel_id'],
  revival_handover: ['vessel_id', 'maintenance_id'],
  toll_fee: ['voyage_id', 'vessel_id'],
  ais_track: ['voyage_id', 'vessel_id'],
  incident_log: ['voyage_id', 'route_id'],
  discharge: ['voyage_id', 'cargo_manifest_id'],
  season_ban: ['route_id'],
}
const refFields = computed(() => refFieldMap[meta.key] ?? [])

// Pipeline 面板
const pipelineLabels: Record<string, { label: string; path: string }> = {
  voyage: { label: '航次全程跟踪', path: '/api/pipeline/voyage/' },
  vessel: { label: '船舶运营全景', path: '/api/pipeline/vessel/' },
  cargo_damage: { label: '货损追溯链', path: '/api/pipeline/damage/' },
  route: { label: '航线安全状态', path: '/api/pipeline/route/' },
  cargo_manifest: { label: '运单装卸核验', path: '/api/pipeline/manifest/' },
  revival_handover: { label: '复航交接核对', path: '/api/pipeline/handover/' },
}
const showPipeline = ref(false)
const pipelineData = ref<Record<string, unknown> | null>(null)
const pipelineSummary = computed<[string, string][]>(() => {
  const summary = pipelineData.value?.summary
  if (!summary || typeof summary !== 'object') return []
  return Object.entries(summary as Record<string, unknown>).map(([key, value]) => [
    key,
    typeof value === 'object' ? JSON.stringify(value) : String(value ?? '—'),
  ])
})
const pipelineSuffix: Record<string, string> = {
  voyage: 'full-track',
  vessel: 'panorama',
  cargo_damage: 'trace',
  route: 'safety',
  cargo_manifest: 'delivery-check',
  revival_handover: 'arrangement',
}

async function loadPipeline(row: EntryRow) {
  const info = pipelineLabels[meta.key]
  if (!info) return
  try {
    const suffix = pipelineSuffix[meta.key] ?? 'full-track'
    pipelineData.value = await fetchJson(`${info.path}${row.id}/${suffix}`)
    showPipeline.value = true
  } catch {
    pipelineData.value = null
  }
}

// 复航交接相关的提示：待试航/待交接的船不能直接派。
const handoverNote = computed(() => {
  if (meta.key === 'maintenance') {
    const awaiting = rows.value.filter((row) => row.status === '待试航').length
    return awaiting
      ? `有 ${awaiting} 条维保记录已完工待试航：须在“维保复航交接”中由机务签收试航、值班调度交接后才能派船。`
      : ''
  }
  if (meta.key === 'voyage') {
    const blocked = rows.value.filter((row) => row.status === '草稿' && !row['复航交接单号']).length
    return blocked ? `有 ${blocked} 条草稿航次未关联复航交接单，排定前请先确认交接单已生效。` : ''
  }
  return ''
})

function openCreate() {
  createValues.value = Object.fromEntries(meta.fields.map((field) => [field, '']))
  errorMessage.value = ''
  showCreate.value = true
}

async function runAction(action: string, row: EntryRow, values: Record<string, string>): Promise<boolean> {
  errorMessage.value = ''
  try {
    const result = await applyAction(meta.key, Number(row.id), action, values)
    if (!result.ok) throw new Error(result.message)
    await reload()
    // 排船/交接成功后再刷新关联面板，让两张安排和发船资格立刻可见。
    if (pipelineLabels[meta.key]) {
      await loadPipeline(row)
    }
    return true
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '操作失败'
    return false
  }
}

async function submitAction() {
  if (!pendingAction.value) return
  acting.value = true
  const { action, row, values } = pendingAction.value
  try {
    // 校验失败时保留弹窗和已填时段，方便按提示改时间后重提。
    if (await runAction(action, row, values)) {
      pendingAction.value = null
    }
  } finally {
    acting.value = false
  }
}

const stats = computed(() => [
  { label: meta.metrics[0], value: total.value },
  { label: meta.metrics[1], value: rows.value.filter((row) => row.status === meta.statuses[1]).length },
  {
    label: meta.metrics[2],
    value: rows.value.filter((row) => row.status === meta.statuses[meta.statuses.length - 1]).length,
  },
])
const statusSummary = computed(() =>
  meta.statuses.map((status) => ({
    status,
    count: rows.value.filter((row) => String(row.status) === status).length,
  })),
)

function resetFilters() {
  filters.value = {}
  void reload()
}

async function exportRows() {
  errorMessage.value = ''
  try {
    await downloadEntries(meta.key, filters.value)
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '导出失败'
  }
}

async function submitCreate() {
  creating.value = true
  errorMessage.value = ''
  try {
    const result = await createEntry(meta.key, createValues.value)
    if (!result.ok) throw new Error(result.message)
    showCreate.value = false
    await reload()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '登记失败'
  } finally {
    creating.value = false
  }
}

async function reload() {
  errorMessage.value = ''
  try {
    const payload = await listEntries(meta.key, filters.value)
    rows.value = payload.items
    total.value = payload.total
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '业务列表读取失败'
  }
}

onMounted(reload)
</script>

<style scoped>
</style>