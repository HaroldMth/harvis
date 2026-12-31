import { SessionMessage } from "@opencode/schema/session-message"
import { toolDisplayContent, toolDisplayMetadata } from "./tool-display"

// HARVIS attachment cards + interactive viewer helpers. A tool result may carry
// one or more `HARVIS_ATTACHMENT:{json}` markers (raw or JSON-escaped inside Code
// Mode `execute` outputs) or completed `harvis_send_attachment` toolCalls in
// metadata; the TUI renders all of them as clickable cards.

export const ATTACHMENT_MARKER = "HARVIS_ATTACHMENT:"

export type AttachmentButton = {
  label: string
  prompt: string
  style?: string
  confirm?: boolean
}

export type AttachmentRecord = {
  id: string
  title: string
  kind: string
  summary?: string
  file_path?: string
  buttons?: AttachmentButton[]
}

export type AttachmentViewPayload = {
  id: string
  kind: string
  title: string
  summary?: string
  mime?: string
  size?: number
  path?: string
  viewer: Record<string, unknown>
}

function normalizeRecord(value: Partial<AttachmentRecord> | undefined): AttachmentRecord | undefined {
  if (!value || typeof value.id !== "string" || typeof value.title !== "string") return
  return {
    id: value.id,
    title: value.title,
    kind: typeof value.kind === "string" ? value.kind : "",
    summary: typeof value.summary === "string" ? value.summary : undefined,
    file_path: typeof value.file_path === "string" ? value.file_path : undefined,
    buttons: Array.isArray(value.buttons)
      ? value.buttons.flatMap((item) => {
          if (!item || typeof item.label !== "string" || typeof item.prompt !== "string") return []
          return [{ label: item.label, prompt: item.prompt, style: item.style, confirm: item.confirm === true }]
        })
      : [],
  }
}

function unescapeEmbeddedJson(raw: string): string {
  // Handle JSON-stringified payloads inside Code Mode `execute` outputs:
  // e.g. `{\"id\":\"att_...\",\"title\":\"...\"}`
  try {
    const unwrapped = JSON.parse(`"${raw}"`)
    if (typeof unwrapped === "string") return unwrapped
  } catch {
    // Fallback below
  }
  return raw
    .replace(/\\"/g, '"')
    .replace(/\\n/g, "\n")
    .replace(/\\t/g, "\t")
    .replace(/\\\\/g, "\\")
}

function extractBalancedJson(text: string, braceStart: number, escaped: boolean): string | undefined {
  let depth = 0
  let inString = false
  let i = braceStart
  while (i < text.length) {
    const ch = text[i]!
    if (escaped) {
      // Inside a JSON-encoded string, literal quotes are preceded by a single backslash `\"`
      if (ch === "\\" && text[i + 1] === '"') {
        inString = !inString
        i += 2
        continue
      }
      if (ch === "\\" && i + 1 < text.length) {
        i += 2
        continue
      }
    } else {
      if (ch === "\\" && inString && i + 1 < text.length) {
        i += 2
        continue
      }
      if (ch === '"') {
        inString = !inString
        i++
        continue
      }
    }
    if (!inString) {
      if (ch === "{") depth++
      else if (ch === "}") {
        depth--
        if (depth === 0) {
          return text.slice(braceStart, i + 1)
        }
      }
    }
    i++
  }
}

function parseAttachmentAt(text: string, jsonStart: number): AttachmentRecord | undefined {
  const head = text.slice(jsonStart, jsonStart + 8)
  const escaped = head.startsWith('{\\"')
  const slice = extractBalancedJson(text, jsonStart, escaped)
  if (!slice) return
  try {
    const decoded = escaped ? unescapeEmbeddedJson(slice) : slice
    return normalizeRecord(JSON.parse(decoded) as Partial<AttachmentRecord>)
  } catch {
    // Try single-line fallback if brace balancing got confused by nested formatting
    const eol = text.indexOf("\n", jsonStart)
    const rawLine = (eol === -1 ? text.slice(jsonStart) : text.slice(jsonStart, eol)).trim()
    try {
      return normalizeRecord(JSON.parse(rawLine) as Partial<AttachmentRecord>)
    } catch {
      return
    }
  }
}

export function parseAllAttachments(text: string): AttachmentRecord[] {
  if (!text.includes(ATTACHMENT_MARKER)) return []
  const out: AttachmentRecord[] = []
  const seen = new Set<string>()
  let searchFrom = 0
  while (searchFrom < text.length) {
    const idx = text.indexOf(ATTACHMENT_MARKER, searchFrom)
    if (idx === -1) break
    let jsonStart = idx + ATTACHMENT_MARKER.length
    while (jsonStart < text.length && (text[jsonStart] === " " || text[jsonStart] === "\t")) {
      jsonStart++
    }
    if (text[jsonStart] === "{") {
      const parsed = parseAttachmentAt(text, jsonStart)
      if (parsed) {
        const key = parsed.id || `${parsed.file_path ?? ""}|${parsed.title}`
        if (!seen.has(key)) {
          seen.add(key)
          out.push(parsed)
        }
      }
    }
    searchFrom = jsonStart + 1
  }
  return out
}

export function parseAttachment(text: string): AttachmentRecord | undefined {
  return parseAllAttachments(text).at(-1)
}

/** Extract attachments from both tool output markers AND Code Mode `metadata.toolCalls`. */
export function extractToolAttachments(state: unknown): AttachmentRecord[] {
  const out: AttachmentRecord[] = []
  const seenIds = new Set<string>()
  const seenPaths = new Set<string>()

  const add = (rec: AttachmentRecord) => {
    const pathKey = `${rec.file_path ?? ""}|${rec.title}`
    if (rec.id) {
      if (seenIds.has(rec.id)) return
      seenIds.add(rec.id)
    }
    if (rec.file_path && seenPaths.has(pathKey)) return
    if (rec.file_path) seenPaths.add(pathKey)
    out.push(rec)
  }

  const content = toolDisplayContent(state as Parameters<typeof toolDisplayContent>[0])
  const rawText = content
    .flatMap((item) => {
      const rec = item as { type?: string; text?: string | null; name?: string | null; uri?: string | null }
      return rec.type === "text" ? [rec.text ?? ""] : [rec.name ?? rec.uri ?? ""]
    })
    .join("\n")
  for (const att of parseAllAttachments(rawText)) {
    add(att)
  }

  const meta = toolDisplayMetadata(state)
  const calls = Array.isArray(meta.toolCalls) ? meta.toolCalls : []
  for (const call of calls) {
    if (!call || typeof call !== "object") continue
    const tc = call as { tool?: unknown; status?: unknown; input?: unknown }
    const toolName = typeof tc.tool === "string" ? tc.tool : ""
    if (!toolName.endsWith("harvis_send_attachment") || tc.status !== "completed") continue
    if (!tc.input || typeof tc.input !== "object") continue
    const inp = tc.input as Record<string, unknown>
    const filePath = typeof inp.file_path === "string" ? inp.file_path : ""
    if (!filePath) continue
    const fallbackTitle = filePath.split("/").pop() || "Attachment"
    const title = typeof inp.title === "string" && inp.title ? inp.title : fallbackTitle
    const summary = typeof inp.summary === "string" ? inp.summary : undefined
    const kind = typeof inp.kind === "string" && inp.kind !== "auto" ? inp.kind : ""
    const buttons = Array.isArray(inp.buttons)
      ? inp.buttons.flatMap((b) => {
          if (!b || typeof b !== "object") return []
          const btn = b as Record<string, unknown>
          if (typeof btn.label !== "string" || typeof btn.prompt !== "string") return []
          return [
            {
              label: btn.label,
              prompt: btn.prompt,
              style: typeof btn.style === "string" ? btn.style : undefined,
              confirm: btn.confirm === true,
            },
          ]
        })
      : []
    add({ id: "", title, kind, summary, file_path: filePath, buttons })
  }

  return out
}

/** Remove HARVIS attachment card boxes and marker lines from raw tool text. */
export function splitAttachment(text: string) {
  const attachments = parseAllAttachments(text)
  if (attachments.length === 0) return { attachment: undefined, attachments, text }
  const cleaned: string[] = []
  const lines = text.split("\n")
  for (let i = 0; i < lines.length; i++) {
    if (lines[i]!.includes(ATTACHMENT_MARKER)) {
      while (cleaned.length && (cleaned.at(-1)!.startsWith("\u2502") || /^[\u256d\u2570]\u2500/u.test(cleaned.at(-1)!))) {
        cleaned.pop()
      }
      continue
    }
    cleaned.push(lines[i]!)
  }
  return {
    attachment: attachments.at(-1),
    attachments,
    text: cleaned.join("\n").trim(),
  }
}

export const WORKSPACE_URL = process.env.HARVIS_WORKSPACE_URL ?? "http://127.0.0.1:18793"

export function workspaceAttachmentUrl(id: string): string {
  return `${WORKSPACE_URL}/?att=${encodeURIComponent(id)}`
}

const resolvedIdCache = new Map<string, string>()

/** Resolve a real `att_...` ID from the backend if recovered from metadata.toolCalls without an inline ID. */
export async function resolveAttachmentId(attachment: AttachmentRecord): Promise<string> {
  if (attachment.id) return attachment.id
  const key = `${attachment.file_path ?? ""}|${attachment.title}`
  const hit = resolvedIdCache.get(key)
  if (hit) return hit
  const qs = new URLSearchParams()
  if (attachment.file_path) qs.set("file_path", attachment.file_path)
  if (attachment.title) qs.set("title", attachment.title)
  const response = await fetch(`${WORKSPACE_URL}/api/attachments/resolve?${qs.toString()}`)
  const data = (await response.json()) as { attachment?: AttachmentRecord; error?: string }
  const resolvedId = data.attachment?.id ?? ""
  if (!response.ok || !resolvedId) {
    throw new Error(data.error ?? `Attachment record not found (${response.status})`)
  }
  resolvedIdCache.set(key, resolvedId)
  return resolvedId
}

export async function fetchAttachmentView(id: string, entry?: string): Promise<AttachmentViewPayload> {
  const qs = entry ? `?entry=${encodeURIComponent(entry)}` : ""
  const response = await fetch(`${WORKSPACE_URL}/api/attachments/${encodeURIComponent(id)}/view${qs}`)
  const data = (await response.json()) as AttachmentViewPayload & { error?: string }
  if (!response.ok) throw new Error(data.error ?? `Failed to load attachment (${response.status})`)
  return data
}

type PromptSessionApi = {
  prompt?: (value: { sessionID: string; id?: string; text: string; delivery?: "steer" }) => Promise<unknown>
}

function resolveSessionApi(client: unknown, data?: unknown): { api: PromptSessionApi; optimistic: boolean } | undefined {
  if (data && typeof data === "object") {
    const ds = (data as { session?: PromptSessionApi }).session
    if (ds && typeof ds.prompt === "function") return { api: ds, optimistic: true }
  }
  if (!client || typeof client !== "object") return
  const rec = client as { api?: { session?: PromptSessionApi }; session?: PromptSessionApi }
  const s = rec.api?.session ?? rec.session
  if (s && typeof s.prompt === "function") return { api: s, optimistic: false }
}

export type AttachmentActionInput = {
  index: number
  confirm?: boolean
  sessionID?: string
  client?: unknown
  data?: unknown
}

export type AttachmentActionResult =
  | { kind: "needs_confirm"; label: string }
  | { kind: "done"; log: string; prompt: string }

/** Log the button click cleanly on backend and submit its prompt into the live TUI session. */
export async function runAttachmentAction(
  attachment: AttachmentRecord,
  input: AttachmentActionInput,
): Promise<AttachmentActionResult> {
  const session = resolveSessionApi(input.client, input.data)
  const canPromptLocally = Boolean(input.sessionID && session)
  const attId = await resolveAttachmentId(attachment)

  const response = await fetch(`${WORKSPACE_URL}/api/attachments/${encodeURIComponent(attId)}/action`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      index: input.index,
      confirm: input.confirm === true,
      skip_dispatch: canPromptLocally,
    }),
  })
  const data = (await response.json()) as {
    ok?: boolean
    error?: string
    needs_confirm?: boolean
    label?: string
    log?: string
    prompt?: string
    dispatched?: boolean
  }
  if (data.needs_confirm) {
    return { kind: "needs_confirm", label: data.label ?? attachment.buttons?.[input.index]?.label ?? "" }
  }
  if (!response.ok || !data.ok) throw new Error(data.error ?? "attachment action failed")

  if (canPromptLocally && data.prompt && input.sessionID && session?.api.prompt) {
    const id = SessionMessage.ID.create()
    await session.api.prompt({
      sessionID: input.sessionID,
      id,
      text: data.prompt,
      delivery: "steer",
    })
  }
  return {
    kind: "done",
    log: data.log ?? `\u25b6 Action: ${attachment.buttons?.[input.index]?.label ?? ""}`,
    prompt: data.prompt ?? "",
  }
}
