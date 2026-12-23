import { SessionMessage } from "@opencode/schema/session-message"

// HARVIS attachment cards + interactive viewer helpers. A tool result may carry
// one or more `HARVIS_ATTACHMENT:{json}` markers; the TUI renders clickable
// cards outside collapsed groups and lets the user view files or run actions.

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

function parseAttachmentLine(raw: string): AttachmentRecord | undefined {
  const trimmed = raw.trim()
  if (!trimmed) return
  try {
    const value = JSON.parse(trimmed) as Partial<AttachmentRecord>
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
  } catch {
    return
  }
}

export function parseAllAttachments(text: string): AttachmentRecord[] {
  const out: AttachmentRecord[] = []
  const seen = new Set<string>()
  for (const line of text.split("\n")) {
    const idx = line.indexOf(ATTACHMENT_MARKER)
    if (idx === -1) continue
    const parsed = parseAttachmentLine(line.slice(idx + ATTACHMENT_MARKER.length))
    if (parsed && !seen.has(parsed.id)) {
      seen.add(parsed.id)
      out.push(parsed)
    }
  }
  return out
}

export function parseAttachment(text: string): AttachmentRecord | undefined {
  return parseAllAttachments(text).at(-1)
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

  const response = await fetch(`${WORKSPACE_URL}/api/attachments/${encodeURIComponent(attachment.id)}/action`, {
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
