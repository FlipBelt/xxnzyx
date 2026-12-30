<template>
  <section class="cleanup-entry" aria-label="历史号码牌管理">
    <div><h3>历史号码牌</h3><p>超过7天的记录不影响报名；确需清理历史报名时，请先备份并核对范围。</p></div>
    <button type="button" class="cleanup-button" @click="open = true">{{ attempt ? '核对上次清理结果' : '管理历史号码牌' }}</button>
    <el-dialog v-model="open" title="清理历史号码牌" class="cleanup-dialog" width="560px" align-center
      :close-on-click-modal="false" :close-on-press-escape="!writing" :show-close="!writing" :before-close="closeDialog">
      <p class="cleanup-caption">仅作用于「{{ activityTitle }}」。日期以北京时间为准，保留所选日期及之后的报名。</p>
      <form class="cleanup-fields" :aria-busy="loading || writing" @submit.prevent="inspect">
        <label>清理此日期之前的报名<input v-model="beforeDate" type="date" :max="today" :disabled="Boolean(attempt) || writing" required /></label>
        <label>指定历史号码牌 <span>选填，留空则核对全部历史号码牌</span><input v-model.trim="plate" maxlength="50" placeholder="例如 001" :disabled="Boolean(attempt) || writing" /></label>
        <label class="cleanup-check"><input v-model="includeScored" type="checkbox" :disabled="Boolean(attempt) || writing" /> 同时清理关联成绩</label>
        <p class="cleanup-caption">默认保留已录成绩的报名。勾选后会同时删除成绩和明细，排行榜随之更新；已抽奖的报名始终保留。</p>
        <button v-if="!attempt" class="cleanup-button" :disabled="loading || writing || !beforeDate">{{ loading ? '正在核对…' : '预览清理范围' }}</button>
      </form>
      <div v-if="preview" class="cleanup-preview" aria-live="polite">
        <h4>将释放 <strong>{{ preview.registration_count }}</strong> 个历史号码牌</h4>
        <dl><div><dt>关联成绩</dt><dd>{{ preview.score_count }} 条</dd></div><div><dt>已抽奖，保留</dt><dd>{{ preview.protected_count }} 人</dd></div><div><dt>已录成绩，保留</dt><dd>{{ preview.retained_score_count }} 人</dd></div></dl>
        <ul v-if="preview.items.length" class="cleanup-records" aria-label="待清理号码牌预览"><li v-for="row in preview.items" :key="row.id"><strong>#{{ row.number_plate }}</strong><span>{{ onsiteDate(row.registered_at) }}</span><span>{{ row.score == null ? '待录分' : `${row.score} 分` }}</span></li></ul>
        <p v-if="preview.registration_count > preview.items.length" class="cleanup-caption">预览前 20 条，本次确认将处理全部 {{ preview.registration_count }} 条。</p>
        <p v-if="!preview.registration_count" class="cleanup-caption">没有符合条件的可清理报名，请核对日期、号码牌或成绩保留选项。</p>
        <label v-else class="cleanup-confirm">不可在此撤销。确认已备份后，输入“清理历史号码牌”<input v-model="confirmation" autocomplete="off" placeholder="清理历史号码牌" :disabled="Boolean(attempt) || writing" /></label>
      </div>
      <p v-if="message" class="cleanup-message" :class="{ 'cleanup-message--error': failed }" :role="failed ? 'alert' : 'status'">{{ message }}</p>
      <template #footer>
        <div class="cleanup-actions"><button type="button" class="cleanup-button" :disabled="writing" @click="open = false">{{ attempt ? '稍后继续核对' : '关闭' }}</button>
          <button v-if="attempt || preview?.registration_count" type="button" class="cleanup-button cleanup-button--danger" :disabled="writing || (!attempt && confirmation !== '清理历史号码牌')" @click="remove">
            {{ writing ? '正在核对结果…' : attempt ? '核对并重试同一操作' : `确认清理 ${preview?.registration_count} 条` }}
          </button>
        </div>
      </template>
    </el-dialog>
  </section>
</template>

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { adminApi, ApiError, newOperationId, type CleanupPreview, type CleanupRequest, type CleanupScope } from './services/api'
import { scoreDrafts } from './services/scoreDrafts'

const props = defineProps<{ activityId: number; activityTitle: string; adminId: number }>()
const emit = defineEmits<{ cleared: [] }>()
const storageKey = `flipbelt_cleanup:${props.adminId}:${props.activityId}`
const today = new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit' }).format(new Date())
const open = ref(false), beforeDate = ref(today), plate = ref(''), includeScored = ref(false)
const preview = ref<CleanupPreview>(), confirmation = ref(''), message = ref(''), failed = ref(false)
const loading = ref(false), writing = ref(false), attempt = ref<CleanupRequest>()
try {
  const saved = JSON.parse(sessionStorage.getItem(storageKey) || 'null') as CleanupRequest | null
  if (saved?.activity_id === props.activityId && saved.operation_id && saved.preview_version && saved.before_date) {
    attempt.value = saved; beforeDate.value = saved.before_date; plate.value = saved.number_plate; includeScored.value = saved.include_scored
    message.value = '上次清理结果待确认。请使用同一操作核对，避免重复清理。'
  }
} catch { /* A new operation must be persisted successfully before sending. */ }
const scope = computed<CleanupScope>(() => ({ activity_id: props.activityId, before_date: beforeDate.value, number_plate: plate.value, include_scored: includeScored.value }))
watch(scope, () => { preview.value = undefined; confirmation.value = ''; if (!attempt.value) message.value = '' })
let generation = 0
function onsiteDate(value: string) { return new Intl.DateTimeFormat('zh-CN', { timeZone: 'Asia/Shanghai' }).format(new Date(/(?:Z|[+-]\d\d:\d\d)$/.test(value) ? value : `${value}Z`)) }
function clearPending() { try { sessionStorage.removeItem(storageKey) } catch { /* The server receipt remains available for the saved operation. */ } }
function closeDialog(done: () => void) { if (!writing.value) done() }
async function inspect() {
  if (attempt.value || loading.value || writing.value) return
  const requested = { ...scope.value }, signature = JSON.stringify(requested), current = ++generation
  loading.value = true; preview.value = undefined; confirmation.value = ''; message.value = ''; failed.value = false
  try {
    const result = await adminApi.cleanupPreview(requested)
    if (current === generation && signature === JSON.stringify(scope.value)) preview.value = result
  } catch (error) {
    if (signature === JSON.stringify(scope.value)) { failed.value = true; message.value = error instanceof Error ? error.message : '核对失败，请重试' }
  } finally { loading.value = false }
}
async function remove() {
  if (writing.value || (!attempt.value && (!preview.value?.registration_count || confirmation.value !== '清理历史号码牌'))) return
  if (!attempt.value && preview.value) {
    const request = { ...scope.value, preview_version: preview.value.preview_version, operation_id: newOperationId(), confirmation: confirmation.value }
    try { sessionStorage.setItem(storageKey, JSON.stringify(request)) }
    catch { failed.value = true; message.value = '当前浏览器无法保留操作回执，请使用可保存会话的浏览器后再清理。'; return }
    attempt.value = request
  }
  writing.value = true; failed.value = false; message.value = ''
  try {
    const request = attempt.value!
    const { receipt } = await adminApi.cleanupReceipt(request.activity_id, request.operation_id)
    const result = receipt ?? await adminApi.cleanupRegistrations(request)
    for (const id of result.registration_ids) scoreDrafts(props.adminId, props.activityId).remove(id)
    attempt.value = undefined; clearPending(); preview.value = undefined; confirmation.value = ''
    message.value = `已释放 ${result.deleted_count} 个号码牌，清理 ${result.deleted_score_count} 条成绩。当天报名和已抽奖记录保持完整。`
    emit('cleared')
  } catch (error) {
    failed.value = true
    if (error instanceof ApiError && error.status && error.status < 500 && error.status !== 408 && error.status !== 401) {
      attempt.value = undefined; clearPending(); preview.value = undefined; confirmation.value = ''
      message.value = `${error.message}。请重新预览。`
    } else message.value = '网络未返回确认，清理可能已经完成。请点击“核对并重试同一操作”读取结果。'
  } finally { writing.value = false }
}
</script>

<style lang="scss">
.cleanup-entry { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 16px; padding: 20px; border: 1px solid var(--fb-border); border-radius: 12px; background: var(--fb-surface); }
.cleanup-entry h3 { margin: 0 0 8px; font-size: 18px; }.cleanup-entry p { margin: 0; color: var(--fb-muted); line-height: 1.6; }
.cleanup-dialog.el-dialog { width: min(560px, calc(100% - 24px)) !important; max-height: calc(100dvh - 32px); overflow-y: auto; border-radius: 12px; padding: 24px; color: var(--fb-ink); }
.cleanup-dialog .el-dialog__title { font-weight: 700; color: var(--fb-ink); }.cleanup-dialog .el-dialog__headerbtn { width: 44px; height: 44px; }.cleanup-dialog .el-dialog__body { padding: 8px 0; }
.cleanup-fields, .cleanup-fields label:not(.cleanup-check), .cleanup-confirm { display: grid; gap: 8px; }.cleanup-fields { gap: 16px; }.cleanup-fields label > span { font-size: 12px; color: var(--fb-muted); }
.cleanup-dialog input:not([type=checkbox]), .cleanup-button { font: inherit; min-height: 44px; border: 1px solid #7a8580; border-radius: 8px; padding: 10px 12px; background: #fff; color: var(--fb-ink); min-width: 0; }
.cleanup-dialog input:not([type=checkbox]) { width: 100%; font-size: 16px; }.cleanup-check { display: flex; align-items: center; gap: 8px; min-height: 44px; }.cleanup-check input { width: 20px; height: 20px; accent-color: #151a17; }
.cleanup-button { cursor: pointer; font-weight: 600; }.cleanup-button:hover:enabled { background: #f5f6f4; border-color: #151a17; }.cleanup-button--danger { color: #973d37; border-color: #973d37; background: #fcefed; }.cleanup-button--danger:hover:enabled { background: #fcefed; }
.cleanup-button:focus-visible, .cleanup-dialog input:focus-visible { outline: 2px solid #151a17; outline-offset: 2px; }.cleanup-button:disabled { cursor: not-allowed; background: #e5e6e4; color: #535d59; border-color: transparent; }
.cleanup-caption { margin: 0 0 16px; color: var(--fb-muted); font-size: 14px; line-height: 1.6; }.cleanup-fields .cleanup-caption { margin: -8px 0 0; }
.cleanup-preview { margin-top: 24px; border-top: 1px solid var(--fb-border); padding-top: 16px; }.cleanup-preview h4 { margin: 0 0 12px; font-size: 16px; }.cleanup-preview h4 strong { font-variant-numeric: tabular-nums; }
.cleanup-preview dl { margin: 0 0 16px; display: grid; gap: 8px; }.cleanup-preview dl > div { display: flex; justify-content: space-between; gap: 16px; }.cleanup-preview dt { color: var(--fb-muted); }.cleanup-preview dd { margin: 0; }
.cleanup-records { margin: 0 0 16px; padding: 0; list-style: none; max-height: 200px; overflow-y: auto; }.cleanup-records li { display: grid; grid-template-columns: 1fr auto auto; gap: 12px; padding: 12px 0; border-top: 1px solid #e5e6e4; font-size: 14px; }.cleanup-records strong { overflow-wrap: anywhere; min-width: 0; }
.cleanup-confirm { color: #973d37; font-size: 14px; line-height: 1.6; }.cleanup-message { padding: 12px; background: #eaf4ed; color: #256044; border-radius: 8px; line-height: 1.6; }.cleanup-message--error { background: #fcefed; color: #973d37; }
.cleanup-actions { display: flex; flex-wrap: wrap; gap: 12px; justify-content: flex-end; }
@media (max-width: 767px) { .cleanup-entry { padding: 16px; }.cleanup-entry > button { width: 100%; }.cleanup-dialog.el-dialog { padding: 20px 16px; }.cleanup-actions > button { flex: 1 1 100%; }.cleanup-actions > button:last-child { order: -1; }.cleanup-dialog .el-dialog__footer { position: sticky; bottom: -20px; background: #fff; padding-top: 16px; padding-bottom: max(8px, env(safe-area-inset-bottom)); }.cleanup-records li { gap: 8px; } }
</style>
