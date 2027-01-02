import { useEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { Camera, CircleAlert, FileImage, ListOrdered, LoaderCircle, Send, Upload, X } from 'lucide-react'
import type { Box, OrderReport, TaskEntry } from './types'
import { boxName } from './types'
import { api, post } from './api'
import { systemProfiles, systemTemplates } from './delivery'
import './composer.css'

interface ComposerProps {
  boxes: Box[]
  initialBox?: string
  execute: boolean
  onClose: () => void
  onSubmitted: (order: Pick<OrderReport, 'task_id'|'order_id'|'box_id'>) => void
}

type FormProps = Pick<ComposerProps, 'onSubmitted' | 'onClose' | 'execute'> & {
  box: Box; entry: TaskEntry; pending: boolean; setPending: (value: boolean) => void
}

type Submission = {
  task_id: string
  orders: { order_id: string; task_item_id?: string }[]
  items?: { task_item_id: string; item_key: string }[]
}
type Field = TaskEntry['fields'][number]
type ImageFile = { name: string; data: string }

function asObject(value: string): Record<string, unknown> {
  let parsed: unknown
  try {
    parsed = JSON.parse(value)
  } catch {
    throw new Error('JSON 格式有误，请检查括号、双引号和逗号。')
  }
  if (!parsed || Array.isArray(parsed) || typeof parsed !== 'object') {
    throw new Error('需求参数须为 JSON 对象。')
  }
  return parsed as Record<string, unknown>
}

function freeTextPayload(entry: TaskEntry, text: string): Record<string, unknown> {
  const required = entry.fields.filter(field => field.required)
  if (required.length !== 1) {
    throw new Error('使用文字描述时，所选需求类型应只有一个必填字段（当前 ' + required.length + ' 个）。')
  }
  return { [required[0].name]: text.trim() }
}

function newBizId(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID()
  }
  return 'manual-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 10)
}

async function readImage(file: File, accepted: string[]): Promise<ImageFile> {
  const extension = file.name.split('.').pop()?.toLowerCase()
  const mime = file.type.toLowerCase() || (extension && ['heic', 'heif'].includes(extension) ? 'image/' + extension : '')
  if (!mime.startsWith('image/') || (accepted.length && !accepted.includes(mime))) {
    throw new Error('不支持该图片格式。支持 ' + accepted.map(t => t.slice(6).toUpperCase()).join(' / '))
  }
  if (!file.size || file.size > 8 * 1024 * 1024) throw new Error('图片为空或超过 8 MB。')
  const data = await new Promise<string>((resolve, reject) => {
    const reader = new FileReader()
    reader.onerror = () => reject(new Error('无法读取图片。'))
    reader.onload = () => resolve(String(reader.result))
    reader.readAsDataURL(file.type ? file : file.slice(0, file.size, mime))
  })
  const original = { data, name: file.name }
  // HEIC/HEIF is normalized by the server, including on browsers without a decoder.
  if (/^image\/hei[cf]$/i.test(mime) || !accepted.includes('image/jpeg')) return original
  const image = new Image()
  image.src = data
  try {
    await image.decode()
    const scale = 2000 / Math.max(image.naturalWidth, image.naturalHeight)
    if (scale >= 1) return original
    const canvas = document.createElement('canvas')
    canvas.width = Math.max(1, Math.round(image.naturalWidth * scale))
    canvas.height = Math.max(1, Math.round(image.naturalHeight * scale))
    const ctx = canvas.getContext('2d')
    if (!ctx) return original
    ctx.fillStyle = '#fff'
    ctx.fillRect(0, 0, canvas.width, canvas.height)
    ctx.drawImage(image, 0, 0, canvas.width, canvas.height)
    return { name: file.name, data: canvas.toDataURL('image/jpeg', 0.85) }
  } catch {
    return original
  }
}

function ExtraField({ field, value, onChange }: {
  field: Field; value: string; onChange: (text: string) => void
}) {
  const props = { value, required: field.required, name: field.name }
  const numeric = field.type === 'number' || field.type === 'integer'
  return (
    <label>
      <span>{field.name}{field.required && ' *'}</span>
      {field.values?.length ? (
        <select {...props} onChange={e => onChange(e.target.value)}>
          <option value="">未指定</option>
          {field.values.map(v => <option key={v}>{v}</option>)}
        </select>
      ) : field.type === 'array' ? (
        <textarea {...props} rows={2} onChange={e => onChange(e.target.value)} />
      ) : (
        <input {...props} type={numeric ? 'number' : 'text'} step={field.type === 'integer' ? 1 : 'any'}
          onChange={e => onChange(e.target.value)} />
      )}
      {field.description && <small>{field.description}</small>}
    </label>
  )
}

function TaskForm({ box, entry, execute, onSubmitted, pending, setPending, onClose }: FormProps) {
  const media = entry.media_fields[0]
  const freeText = entry.accepts_free_text
  const fields = entry.fields.filter(f => !f.media)
  const sample = entry.sample_payload
  const example = freeText ? String(sample[fields.find(f => f.required)?.name ?? ''] ?? '') : JSON.stringify(sample, null, 2)
  const [text, setText] = useState('')
  const [extra, setExtra] = useState<Record<string, string>>({})
  const [photo, setPhoto] = useState<ImageFile>()
  const [reading, setReading] = useState(false)
  const [hover, setHover] = useState(false)
  const [error, setError] = useState('')
  const filePicker = useRef<HTMLInputElement>(null)
  const camera = useRef<HTMLInputElement>(null)
  const extraFields = useRef<HTMLDetailsElement>(null)
  const fileVersion = useRef(0)
  const attempt = useRef<{ body: string; id: string } | null>(null)

  async function chooseFile(file?: File) {
    if (!file || !media || pending) return
    const version = ++fileVersion.current
    setError('')
    setPhoto(undefined)
    setReading(true)
    try {
      const image = await readImage(file, media.accept)
      if (version === fileVersion.current) setPhoto(image)
    } catch (err) {
      if (version === fileVersion.current) setError((err as Error).message)
    } finally {
      if (version === fileVersion.current) setReading(false)
    }
  }

  function fillExample() {
    setError('')
    if (!media) {
      if (text && text !== example && !window.confirm('清空已填写的需求内容？')) return
      setText(text ? '' : example)
      return
    }
    const data = sample[media.name]
    if (!photo && typeof data === 'string' && data.startsWith('data:image/')) {
      setPhoto({ name: '示例图片', data })
    }
    const values: Record<string, string> = {}
    for (const f of fields) {
      const v = sample[f.name]
      if (v != null) values[f.name] = Array.isArray(v) ? v.join('\n') : String(v)
    }
    if (Object.keys(values).length && extraFields.current) extraFields.current.open = true
    setExtra({ ...values, ...extra })
  }

  function payload() {
    if (!media) {
      if (!text.trim()) throw new Error('请填写需求参数。')
      return asObject(text.trim())
    }
    const data: Record<string, unknown> = {}
    if (photo) data[media.name] = photo.data
    else if (entry.fields.some(f => f.media && f.required)) throw new Error('请先选择图片。')
    for (const f of fields) {
      const v = extra[f.name]?.trim()
      if (!v) continue
      if (f.type === 'array') data[f.name] = v.split('\n').map(line => line.trim()).filter(Boolean)
      else if (f.type === 'number' || f.type === 'integer') data[f.name] = Number(v)
      else data[f.name] = v
    }
    if (!Object.keys(data).length) throw new Error('请选择图片或填写需求信息。')
    return data
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (pending || reading) return
    setError('')
    try {
      if (freeText && !text.trim()) throw new Error('请填写需求描述。')
      const taskPayload = freeText ? freeTextPayload(entry, text) : payload()
      const description = entry.trigger.split('\n')[0].trim() || entry.task_type
      setPending(true)
      const task = {
        execute,
        biz_type: entry.task_type,
        task_type: entry.task_type,
        task_name: description,
        task_content: freeText ? text.trim() : description,
        box_id: box.box_id,
        box_task: entry.task_type,
        payload: taskPayload,
      }
      const body = JSON.stringify(task)
      if (attempt.current?.body !== body) attempt.current = { body, id: newBizId() }
      const { id } = attempt.current
      const data = await post<Submission>(api.tasks, { ...task, biz_id: id }, id)
      if (!data.task_id) throw new Error('未返回需求编号，请先核对需求记录。')
      onSubmitted({ task_id: data.task_id, box_id: box.box_id, order_id: data.orders[0]?.order_id })
    } catch (err) {
      setError((err as Error).message)
    } finally {
      setPending(false)
    }
  }

  return (
    <form onSubmit={submit} onPaste={e => {
      const file = e.clipboardData.files[0]
      if (media && file) {
        e.preventDefault()
        void chooseFile(file)
      }
    }}>
      <fieldset disabled={pending}>
        <>
          <div className="composer-caption">
            <label htmlFor="composer-content">{media ? '需求图片' : freeText ? '需求描述' : '需求参数 · JSON'}</label>
            {Object.keys(sample).length > 0 && (
              <button type="button" disabled={reading} onClick={fillExample}>{!media && text ? '清空' : '填入示例'}</button>
            )}
          </div>
          {media ? <>
            <div className={'composer-drop' + (hover ? ' dragging' : '')}
              onDragOver={e => { e.preventDefault(); setHover(true) }}
              onDragLeave={() => setHover(false)}
              onDrop={e => { e.preventDefault(); setHover(false); void chooseFile(e.dataTransfer.files[0]) }}>
              <input id="composer-content" type="file" hidden ref={filePicker} accept={media.accept.join(',')}
                onChange={e => { void chooseFile(e.target.files?.[0]); e.target.value = '' }} />
              <input type="file" hidden capture="environment" accept="image/*" ref={camera}
                onChange={e => { void chooseFile(e.target.files?.[0]); e.target.value = '' }} />
              {photo && (
                /^data:image\/hei[cf]/i.test(photo.data)
                  ? <FileImage size={34} />
                  : <img alt={photo.name} src={photo.data} />
              )}
              {photo && <span>{photo.name}</span>}
              <div>
                <button type="button" onClick={() => filePicker.current?.click()}>
                  <Upload size={15} />{reading ? '读取中…' : photo ? '替换图片' : '上传图片'}
                </button>
                <button type="button" onClick={() => camera.current?.click()}><Camera size={15} />拍照</button>
                {photo && <button type="button" onClick={() => setPhoto(undefined)}>移除</button>}
              </div>
              {!photo && <small>{media.accept.map(t => t.slice(6).toUpperCase()).join(' / ')} · 8 MB</small>}
            </div>
            {fields.length > 0 && <details ref={extraFields}>
              <summary>补充信息</summary>
              <div className="composer-fields">
                {fields.map(f => <ExtraField key={f.name} field={f} value={extra[f.name] ?? ''}
                  onChange={value => setExtra({ ...extra, [f.name]: value })} />)}
              </div>
            </details>}
          </> : (
            <textarea id="composer-content" className={freeText ? '' : 'structured'}
              autoFocus spellCheck={false} rows={freeText ? 5 : 10} value={text}
              placeholder={freeText ? '描述你的业务需求' : '{}'}
              onChange={e => { setText(e.target.value); setError('') }} />
          )}
        </>
      </fieldset>
      {error && <div role="alert"><CircleAlert size={16} />{error}</div>}
      <div className="composer-actions">
        <button type="button" disabled={pending} onClick={onClose}>取消</button>
        <button className="composer-primary" disabled={pending || reading} type="submit">
          {pending ? <LoaderCircle size={16} /> : <Send size={15} />}{pending ? '提交中…' : '提交需求'}
        </button>
      </div>
    </form>
  )
}

type PlanStep = { item_key: string; box_id: string; box_task: string; ready: boolean }
type Changes = { created: string[]; updated: string[]; preview_sha256: string }
type PlanCheck = { valid: boolean; items: PlanStep[]; changes?: Changes }

function SystemDeliveryForm({ boxes, box, entry, execute, onSubmitted, pending, setPending, onClose }: FormProps & { boxes: Box[] }) {
  const [template, setTemplate] = useState('basic_system')
  const [profile, setProfile] = useState('')
  const [title, setTitle] = useState<string>()
  const [description, setDescription] = useState<string>()
  const [base, setBase] = useState('')
  const [goal, setGoal] = useState('verify')
  const [customize, setCustomize] = useState(false)
  const canSelectProfile = template === 'basic_system' && !(base.trim() && customize)
  const selected = canSelectProfile ? systemProfiles.find(p => p.id === profile) : undefined
  const canUpdate = selected?.id === 'factory-ai-system' && !customize
  const updating = canUpdate && !!base.trim()
  const [error, setError] = useState('')
  const [checked, setChecked] = useState<{ body: ReturnType<typeof request>; items: PlanStep[]; changes?: Changes }>()
  const preview = checked?.body.execute === execute ? checked : undefined
  const formRef = useRef<HTMLFormElement>(null)

  useEffect(() => {
    if (preview || error) formRef.current?.scrollIntoView({ block: 'end' })
  }, [preview, error])

  function request(form: HTMLFormElement) {
    const fields = new FormData(form)
    const name = String(fields.get('name') || '').trim()
    const requirement = String(fields.get('requirement') || '').trim()
    const baseId = String(fields.get('base_id') || '').trim().toLowerCase()
    if (!name || !requirement) throw new Error('请填写系统名称和业务需求。')
    if (baseId && !/^[0-9a-f]{32}$/.test(baseId)) throw new Error('已有工程编号应为 32 位十六进制字符。')
    return {
      execute, biz_id: newBizId(), biz_type: 'system_delivery', task_type: 'system_delivery',
      task_name: name, task_content: requirement, box_id: box.box_id, box_task: entry.task_type,
      payload: {
        name, requirement, template, goal, customize,
        ...(baseId && { base_id: baseId }),
        ...(selected && { profile: selected.id }),
      },
    }
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (pending) return
    setError('')
    try {
      if (!preview) {
        const body = request(event.currentTarget)
        setPending(true)
        const result = await post<PlanCheck>(api.tasks + '/check', body)
        if (!result.valid || !result.items?.length) throw new Error('未生成交付计划，请检查需求和流程权限。')
        if (updating && !result.changes?.preview_sha256) throw new Error('未返回增量变更清单，请检查服务版本。')
        setChecked({ body, items: result.items, changes: result.changes })
        return
      }
      // Bind updates to the preview and reuse the checked key after a failed response.
      setPending(true)
      const { body: checkedBody, changes } = preview
      const body = changes ? {
        ...checkedBody, payload: { ...checkedBody.payload, preview_sha256: changes.preview_sha256 },
      } : checkedBody
      const data = await post<Submission>(api.tasks, body, body.biz_id)
      if (!data.task_id) throw new Error('未返回需求编号，请先核对需求记录。')
      // Show the last executed step, including a failed check or the final archive inspection.
      for (const step of [...preview.items].reverse()) {
        const item = data.items?.find(i => i.item_key === step.item_key)
        const order = item && data.orders.find(o => o.task_item_id === item.task_item_id)
        if (order) {
          onSubmitted({ task_id: data.task_id, box_id: step.box_id, order_id: order.order_id })
          return
        }
      }
      onSubmitted({ task_id: data.task_id, box_id: body.box_id, order_id: data.orders[0]?.order_id })
    } catch (err) {
      setError((err as Error).message)
    } finally {
      setPending(false)
    }
  }

  return (
    <form ref={formRef} onSubmit={submit}>
      <fieldset className="delivery-fields" disabled={pending} onChange={() => { setChecked(undefined); setError('') }}>
        <label>{updating ? '本次需求名称' : '系统名称'}
          <input name="name" autoFocus required maxLength={80} placeholder="例如，订单管理系统"
            value={title ?? selected?.name ?? ''} onChange={e => setTitle(e.target.value)} />
        </label>
        <div className="composer-fields">
          <label>系统模板
            <select value={template} onChange={e => { setTemplate(e.target.value); setProfile(''); setBase('') }}>
              {systemTemplates.map(([id, title]) => <option key={id} value={id}>{title}</option>)}
            </select>
          </label>
          <label>交付目标
            <select value={goal} onChange={e => setGoal(e.target.value)}>
              <option value="generate" disabled={customize || updating}>仅生成工程</option>
              <option value="verify">生成并验证</option>
              <option value="release">验证并生成本地发布包</option>
            </select>
          </label>
        </div>
        {canSelectProfile && <label>业务项目
          <select value={profile} onChange={e => { setProfile(e.target.value); setBase('') }}>
            <option value="">模板默认</option>
            {systemProfiles.map(p => <option key={p.id} value={p.id}>{p.name}（{p.edition}）</option>)}
          </select>
        </label>}
        {selected && <small>{selected.scope}</small>}
        <small>{goal === 'generate' ? '仅生成模板工程，不运行构建或验收。'
          : template === 'basic_system' ? '验证前后端构建、数据库持久化和浏览器端到端流程。'
            : '验证后端架构、接口契约和前端构建，不含端到端业务验收。'}
          {goal === 'release' && '源码包仅在本地归档并巡检，不部署到生产环境。'}</small>
        <label>业务需求
          <textarea name="requirement" required maxLength={4000} rows={4} placeholder="描述使用者、业务流程和验收标准"
            value={description ?? selected?.requirement ?? ''} onChange={e => setDescription(e.target.value)} />
        </label>
        <label className="delivery-customize">
          <input type="checkbox" checked={customize} disabled={goal === 'generate' || updating}
            onChange={e => { setCustomize(e.target.checked); setBase('') }} />
          使用 Coding Agent 定制功能
        </label>
        {(customize || canUpdate) ? <>
          <label>已有工程编号（选填）
            <input name="base_id" value={base} spellCheck={false} placeholder="填写 32 位工程编号，留空新建"
              onChange={e => {
                setBase(e.target.value)
                if (customize) setProfile('')
                if (canUpdate && e.target.value.trim() && goal === 'generate') setGoal('verify')
              }} />
          </label>
          <small>{customize ? '请选用原工程的模板。定制会生成独立副本，保留原工程。'
            : '留空新建经营版。填写编号后按经营版清单增量更新副本，保留原系统名称和包名，验收后获得新工程编号。'}</small>
        </> : <small>默认按模板生成，需求中的个性化功能需开启定制并完成验证。</small>}
      </fieldset>
      {preview && <section className="delivery-plan" aria-live="polite">
        <strong>交付计划 · {preview.items.length} 步</strong>
        <ol>{preview.items.map(step => {
          const target = boxes.find(b => b.box_id === step.box_id)
          return <li key={step.item_key}>{target ? boxName(target) : step.item_key}</li>
        })}</ol>
        {preview.changes && <details>
          <summary>增量变更 · 新增 {preview.changes.created.length} 个文件，修改 {preview.changes.updated.length} 个文件</summary>
          {preview.changes.created.map(name => <code key={name}>新增 {name}</code>)}
          {preview.changes.updated.map(name => <code key={name}>修改 {name}</code>)}
        </details>}
        {pending && execute && <small>正在执行交付计划，构建可能需要几分钟。</small>}
      </section>}
      {error && <div role="alert"><CircleAlert size={16} />{error}</div>}
      <div className="composer-actions">
        <button type="button" disabled={pending} onClick={onClose}>取消</button>
        <button className="composer-primary" disabled={pending} type="submit">
          {pending ? <LoaderCircle size={16} /> : preview ? <Send size={15} /> : <ListOrdered size={16} />}
          {preview ? pending ? '提交中…' : '确认提交' : pending ? '预览中…' : '预览交付计划'}
        </button>
      </div>
    </form>
  )
}

const isPlanner = (entry: TaskEntry) => entry.task_type === 'plan_system'
const hasPlanner = (box: Box) => box.task_entries.some(isPlanner)

export default function Composer({ boxes, initialBox, execute, onClose, onSubmitted }: ComposerProps) {
  // Delivery workers only run as part of the plan returned by the task service.
  const targets = boxes.map(b => ({
    ...b, task_entries: b.task_entries.filter(t => !t.task_type.startsWith('delivery_')),
  })).filter(b => b.task_entries.length)
  const [target, setTarget] = useState(() => targets.find(b => b.box_id === initialBox)?.box_id
    ?? targets.find(hasPlanner)?.box_id
    ?? targets.find(b => b.task_entries.some(t => t.accepts_free_text))?.box_id ?? targets[0]?.box_id)
  const [task, setTask] = useState('')
  const [pending, setPending] = useState(false)
  const dialog = useRef<HTMLDialogElement>(null)
  const box = targets.find(b => b.box_id === target)
  const entry = box?.task_entries.find(t => t.task_type === task)
    ?? box?.task_entries.find(isPlanner) ?? box?.task_entries.find(t => t.accepts_free_text) ?? box?.task_entries[0]

  useEffect(() => {
    const el = dialog.current!
    el.showModal()
    return () => el.close()
  }, [])

  return (
    <dialog className="bee-composer" ref={dialog} aria-labelledby="composer-title"
      onCancel={e => { e.preventDefault(); if (!pending) onClose() }}>
      <div className="composer-heading">
        <h2 id="composer-title">提交需求</h2>
        <button type="button" aria-label="关闭" title="关闭" disabled={pending} onClick={onClose}><X size={18} /></button>
      </div>
      {targets.length > 0 && <label className="composer-target">
        <span>需求交付流程</span>
        <select disabled={pending} value={target} onChange={e => { setTarget(e.target.value); setTask('') }}>
          {targets.map(b => <option key={b.box_id} value={b.box_id}>{hasPlanner(b) ? '系统构建与迭代' : boxName(b)}</option>)}
        </select>
      </label>}
      {box && entry ? <>
        {box.task_entries.length > 1 && <label className="composer-target">
          <span>需求类型</span>
          <select disabled={pending} value={entry.task_type} onChange={e => setTask(e.target.value)}>
            {box.task_entries.map(t => <option key={t.task_type}>{t.task_type}</option>)}
          </select>
        </label>}
        {!isPlanner(entry) && <small className="composer-description">{entry.trigger.split('\n')[0]}</small>}
        {!execute && <small className="composer-description">当前权限仅可提交，履约单将等待执行。</small>}
        {isPlanner(entry)
          ? <SystemDeliveryForm key={box.box_id} boxes={boxes} box={box} entry={entry} execute={execute}
              onSubmitted={onSubmitted} pending={pending} setPending={setPending} onClose={onClose} />
          : <TaskForm execute={execute} key={box.box_id + ':' + entry.task_type} entry={entry} box={box}
              onSubmitted={onSubmitted} pending={pending} setPending={setPending} onClose={onClose} />}
      </> : <p role="alert">当前账号没有可用的需求入口，请联系管理员开通。</p>}
    </dialog>
  )
}
