import { TextAttributes } from "@opentui/core"
import { openUrl } from "@opencode/util/open"
import { createEffect, createMemo, createSignal, For, Match, Show, Switch } from "solid-js"
import { Keymap } from "../context/keymap"
import { useTheme, useThemes } from "../context/theme"
import { useClient } from "../context/client"
import { useData } from "../context/data"
import { use } from "../routes/session/render-context"
import { DialogButtons, DialogHeader, DialogLayout, useDialog } from "../ui/dialog"
import { useToast } from "../ui/toast"
import { fileTypeIcon, useWorkspace, WORKSPACE_ICONS } from "../context/workspace"
import {
  fetchAttachmentView,
  resolveAttachmentId,
  runAttachmentAction,
  workspaceAttachmentUrl,
  type AttachmentRecord,
  type AttachmentViewPayload,
} from "../util/attachment"

type RunOptions = {
  sessionID?: string
  client?: unknown
  data?: unknown
  onDone?: (log: string) => void
  onError?: (error: unknown) => void
}

const WEB_NATIVE_KINDS = new Set(["image", "html", "audio", "video", "pdf"])

async function activate(
  attachment: AttachmentRecord,
  index: number,
  dialog: ReturnType<typeof useDialog>,
  opts: RunOptions,
) {
  const attempt = async (confirm: boolean) => {
    const result = await runAttachmentAction(attachment, {
      index,
      confirm,
      sessionID: opts.sessionID,
      client: opts.client,
      data: opts.data,
    })
    if (result.kind === "needs_confirm") {
      dialog.replace(() => (
        <DialogAttachmentConfirm
          label={result.label}
          run={async () => {
            dialog.clear()
            await run(attachment, index, opts, true)
          }}
        />
      ))
      return
    }
    dialog.clear()
    opts.onDone?.(result.log)
  }
  try {
    await attempt(false)
  } catch (error) {
    opts.onError?.(error)
  }
}

async function run(attachment: AttachmentRecord, index: number, opts: RunOptions, confirm: boolean) {
  try {
    const result = await runAttachmentAction(attachment, {
      index,
      confirm,
      sessionID: opts.sessionID,
      client: opts.client,
      data: opts.data,
    })
    if (result.kind === "done") opts.onDone?.(result.log)
  } catch (error) {
    opts.onError?.(error)
  }
}

function DialogAttachmentConfirm(props: { label: string; run: () => Promise<void> }) {
  const dialog = useDialog()
  const theme = useTheme().surface("dialog")
  const [active, setActive] = createSignal(1)
  const buttons = createMemo(() => [
    { label: "cancel", run: () => dialog.clear() },
    { label: "run action", run: () => void props.run() },
  ])

  Keymap.createLayer(() => ({
    mode: "modal",
    commands: [
      { bind: "return", title: "Confirm", group: "Attachment", run: () => void buttons()[active()]?.run() },
      {
        bind: "left",
        title: "Previous",
        group: "Attachment",
        run: () => {
          setActive((value) => (value === 0 ? 1 : 0))
        },
      },
      {
        bind: "right",
        title: "Next",
        group: "Attachment",
        run: () => {
          setActive((value) => (value === 0 ? 1 : 0))
        },
      },
    ],
  }))

  return (
    <DialogLayout
      header={<DialogHeader title="Run this action?" />}
      buttons={<DialogButtons buttons={buttons()} active={active()} onActive={setActive} />}
    >
      <text fg={theme.text.base} wrapMode="word">
        {props.label}
      </text>
    </DialogLayout>
  )
}

function formatSize(bytes?: number): string {
  if (bytes === undefined || bytes < 0) return ""
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
}

function DialogAttachmentViewer(props: {
  attachment: AttachmentRecord
  opts: RunOptions
  onRunButton: (index: number) => void
}) {
  const dialog = useDialog()
  const theme = useTheme().surface("dialog")
  const { currentSyntax: syntax } = useThemes()
  const toast = useToast()

  const [loading, setLoading] = createSignal(true)
  const [error, setError] = createSignal<string>()
  const [payload, setPayload] = createSignal<AttachmentViewPayload>()
  const [logFilter, setLogFilter] = createSignal<"ALL" | "ERROR" | "WARN">("ALL")
  const [archivePreview, setArchivePreview] = createSignal<{ entry: string; text: string }>()

  const load = async (entry?: string) => {
    if (!entry) setLoading(true)
    setError(undefined)
    try {
      const attId = await resolveAttachmentId(props.attachment)
      const next = await fetchAttachmentView(attId, entry)
      setPayload(next)
      if (entry && next.viewer?.preview && typeof next.viewer.preview === "object") {
        const p = next.viewer.preview as { entry?: string; text?: string }
        setArchivePreview({ entry: p.entry ?? entry, text: p.text ?? "" })
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setLoading(false)
    }
  }

  createEffect(() => {
    void load()
  })

  const openWeb = () => {
    void resolveAttachmentId(props.attachment)
      .then((attId) => openUrl(workspaceAttachmentUrl(attId)))
      .catch((err) =>
        toast.show({ message: err instanceof Error ? err.message : String(err), variant: "error" }),
      )
  }

  const kind = createMemo(() => payload()?.kind ?? props.attachment.kind ?? "fallback")
  const viewer = createMemo(() => payload()?.viewer ?? {})

  const filteredLogs = createMemo(() => {
    const raw = String(viewer().text ?? "")
    const lines = raw.split("\n")
    const mode = logFilter()
    if (mode === "ALL") return lines.slice(0, 600)
    return lines
      .filter((line) => {
        const up = line.toUpperCase()
        if (mode === "ERROR") return up.includes("ERROR") || up.includes("FATAL") || up.includes("EXCEPTION")
        return up.includes("WARN") || up.includes("ERROR") || up.includes("FATAL")
      })
      .slice(0, 600)
  })

  const tableLines = createMemo(() => {
    const headers = (viewer().headers as string[] | undefined) ?? []
    const rows = (viewer().rows as string[][] | undefined) ?? []
    const out: string[] = []
    if (headers.length) out.push(headers.join(" | "))
    if (headers.length) out.push(headers.map(() => "---").join(" | "))
    for (const r of rows.slice(0, 120)) out.push(r.join(" | "))
    if (rows.length > 120) out.push(`... (${rows.length - 120} more rows; open Web Viewer for full sortable grid)`)
    return out.join("\n")
  })

  const sqliteSummary = createMemo(() => {
    const tables = (viewer().tables as { name?: string; rows?: number }[] | undefined) ?? []
    const schema = String(viewer().schema ?? "")
    const preview = viewer().preview as { table?: string; columns?: string[]; rows?: string[][] } | undefined
    const lines = ["Tables (read-only):"]
    for (const t of tables) lines.push(`  • ${t.name} (${t.rows ?? 0} rows)`)
    if (preview?.table && preview.columns) {
      lines.push("", `Preview: ${preview.table}`, preview.columns.join(" | "))
      for (const r of (preview.rows ?? []).slice(0, 40)) lines.push(r.join(" | "))
    }
    if (schema) lines.push("", "Schema:", schema)
    return lines.join("\n")
  })

  const buttons = createMemo(() => {
    const out: { label: string; run: () => void }[] = [
      { label: "Open Web Viewer", run: openWeb },
      ...(props.attachment.buttons ?? []).map((b, idx) => ({
        label: `[${idx + 1}] ${b.label}`,
        run: () => props.onRunButton(idx),
      })),
      { label: "Close", run: () => dialog.clear() },
    ]
    return out
  })
  const [activeBtn, setActiveBtn] = createSignal(0)

  Keymap.createLayer(() => ({
    mode: "modal",
    commands: [
      { bind: "o", title: "Open Web Viewer", group: "Attachment", run: openWeb },
      { bind: "return", title: "Activate", group: "Attachment", run: () => buttons()[activeBtn()]?.run() },
      {
        bind: "left",
        title: "Prev Button",
        group: "Attachment",
        run: () => {
          setActiveBtn((v) => (v - 1 + buttons().length) % buttons().length)
        },
      },
      {
        bind: "right",
        title: "Next Button",
        group: "Attachment",
        run: () => {
          setActiveBtn((v) => (v + 1) % buttons().length)
        },
      },
    ],
  }))

  return (
    <DialogLayout
      header={
        <DialogHeader
          title={`\u{1F4CE} ${props.attachment.title}`}
          description={`${kind()} ${formatSize(payload()?.size)} · ${payload()?.path ?? props.attachment.file_path ?? ""}`}
        />
      }
      buttons={<DialogButtons buttons={buttons()} active={activeBtn()} onActive={setActiveBtn} />}
      grow
    >
      <Show when={!loading()} fallback={<text fg={theme.text.muted}>Loading attachment...</text>}>
        <Show
          when={!error()}
          fallback={
            <box flexDirection="column" gap={1}>
              <text fg={theme.text.feedback.error.base} wrapMode="word">
                {error()}
              </text>
              <text fg={theme.text.muted} wrapMode="word">
                Make sure HARVIS Workspace is running (byteai.service or `python main.py --workspace`).
              </text>
            </box>
          }
        >
          <scrollbox flexGrow={1} maxHeight={26}>
            <Switch fallback={<text fg={theme.text.base} wrapMode="word">{String(viewer().preview ?? viewer().text ?? "(no text preview)")}</text>}>
              <Match when={kind() === "markdown"}>
                <markdown
                  syntaxStyle={syntax()}
                  conceal={true}
                  content={String(viewer().text ?? "")}
                  fg={theme.text.base}
                  bg={theme.background.base}
                />
              </Match>
              <Match when={kind() === "diff"}>
                <code
                  width="100%"
                  conceal={false}
                  wrapMode="word"
                  filetype="diff"
                  syntaxStyle={syntax()}
                  content={String(viewer().text ?? "")}
                  fg={theme.text.base}
                />
              </Match>
              <Match when={kind() === "code" || kind() === "config" || (kind() === "diagram" && Boolean(viewer().text))}>
                <code
                  width="100%"
                  conceal={false}
                  wrapMode="word"
                  filetype={String(viewer().language ?? viewer().format ?? "text")}
                  syntaxStyle={syntax()}
                  content={String(viewer().text ?? "")}
                  fg={theme.text.base}
                />
              </Match>
              <Match when={kind() === "log"}>
                <box flexDirection="column" gap={1}>
                  <box flexDirection="row" gap={2}>
                    <For each={["ALL", "ERROR", "WARN"] as const}>
                      {(mode) => (
                        <box onMouseUp={() => setLogFilter(mode)}>
                          <text fg={logFilter() === mode ? theme.text.feedback.info.base : theme.text.muted}>
                            [{mode}]
                          </text>
                        </box>
                      )}
                    </For>
                  </box>
                  <For each={filteredLogs()}>
                    {(line) => (
                      <text
                        fg={
                          line.toUpperCase().includes("ERROR") || line.toUpperCase().includes("FATAL")
                            ? theme.text.feedback.error.base
                            : line.toUpperCase().includes("WARN")
                              ? theme.text.feedback.warning.base
                              : theme.text.base
                        }
                        wrapMode="word"
                      >
                        {line}
                      </text>
                    )}
                  </For>
                </box>
              </Match>
              <Match when={kind() === "table"}>
                <text fg={theme.text.base} wrapMode="word">
                  {tableLines()}
                </text>
              </Match>
              <Match when={kind() === "sqlite"}>
                <text fg={theme.text.base} wrapMode="word">
                  {sqliteSummary()}
                </text>
              </Match>
              <Match when={kind() === "archive"}>
                <box flexDirection="column" gap={1}>
                  <Show when={archivePreview()}>
                    {(preview) => (
                      <box flexDirection="column" border={["left"]} borderColor={theme.text.feedback.info.base} paddingLeft={1}>
                        <text fg={theme.text.feedback.info.base}>Entry: {preview().entry}</text>
                        <text fg={theme.text.base} wrapMode="word">
                          {preview().text.slice(0, 4000)}
                        </text>
                      </box>
                    )}
                  </Show>
                  <For each={((viewer().entries as { name?: string; size?: number; is_dir?: boolean }[]) ?? []).slice(0, 120)}>
                    {(entry) => (
                      <box
                        onMouseUp={() => {
                          if (!entry.is_dir && entry.name) void load(entry.name)
                        }}
                      >
                        <text fg={entry.is_dir ? theme.text.muted : theme.text.base}>
                          {entry.is_dir ? "[dir] " : "• "}
                          {entry.name} {entry.is_dir ? "" : `(${formatSize(entry.size)})`}
                        </text>
                      </box>
                    )}
                  </For>
                </box>
              </Match>
              <Match when={WEB_NATIVE_KINDS.has(kind()) || kind() === "diagram"}>
                <box flexDirection="column" gap={1}>
                  <text fg={theme.text.base} wrapMode="word">
                    {kind().toUpperCase()} attachments render interactively (pan/zoom, sandboxed HTML iframe, waveform audio, video scrubber, or PDF) in the HARVIS Workspace Web Viewer.
                  </text>
                  <text fg={theme.text.feedback.info.base}>URL: {workspaceAttachmentUrl(props.attachment.id)}</text>
                  <Show when={viewer().source}>
                    <code
                      width="100%"
                      conceal={false}
                      wrapMode="word"
                      filetype="html"
                      syntaxStyle={syntax()}
                      content={String(viewer().source ?? "").slice(0, 8000)}
                      fg={theme.text.base}
                    />
                  </Show>
                </box>
              </Match>
            </Switch>
          </scrollbox>
        </Show>
      </Show>
    </DialogLayout>
  )
}

/** A HARVIS attachment card. Click the card to open its interactive viewer or click a button to run its prompt. */
export function AttachmentCard(props: { attachment: AttachmentRecord }) {
  const theme = useTheme()
  const dialog = useDialog()
  const toast = useToast()
  const client = useClient()
  const data = useData()
  const ctx = use()
  const [busy, setBusy] = createSignal<number>()
  const [hoverOpen, setHoverOpen] = createSignal(false)

  const buttons = createMemo(() => props.attachment.buttons ?? [])
  const runOpts = (): RunOptions => ({
    sessionID: ctx.sessionID,
    client,
    data,
    onDone: (log) => {
      toast.show({ message: log, variant: "info" })
      setBusy(undefined)
    },
    onError: (error) => {
      toast.show({ message: error instanceof Error ? error.message : String(error), variant: "error" })
      setBusy(undefined)
    },
  })

  const openAction = (index: number) => {
    if (busy() !== undefined) return
    setBusy(index)
    void activate(props.attachment, index, dialog, runOpts())
  }

  const workspace = useWorkspace()

  const openViewer = () => {
    if (workspace) {
      workspace.openFile(props.attachment)
      return
    }
    if (WEB_NATIVE_KINDS.has(props.attachment.kind)) {
      void resolveAttachmentId(props.attachment)
        .then((attId) => openUrl(workspaceAttachmentUrl(attId)))
        .catch(() => {})
    }
    dialog.replace(
      () => <DialogAttachmentViewer attachment={props.attachment} opts={runOpts()} onRunButton={openAction} />,
      undefined,
      { size: "xlarge" },
    )
  }

  const openWeb = () => {
    void resolveAttachmentId(props.attachment)
      .then((attId) => openUrl(workspaceAttachmentUrl(attId)))
      .catch((err) =>
        toast.show({ message: err instanceof Error ? err.message : String(err), variant: "error" }),
      )
  }

  return (
    <box paddingLeft={1} marginTop={1} border={["left"]} borderColor={theme.text.feedback.info.base}>
      <box
        flexDirection="row"
        gap={1}
        paddingLeft={1}
        onMouseOver={() => setHoverOpen(true)}
        onMouseOut={() => setHoverOpen(false)}
        onMouseUp={openViewer}
      >
        <text fg={hoverOpen() ? theme.text.feedback.info.base : theme.text.base} attributes={TextAttributes.BOLD}>
          {fileTypeIcon(props.attachment.kind, props.attachment.file_path)} {props.attachment.title}
        </text>
        <Show when={props.attachment.kind}>
          <text fg={theme.text.muted}>[{props.attachment.kind}]</text>
        </Show>
        <text fg={theme.text.feedback.info.base}>[Inspect]</text>
      </box>
      <Show when={props.attachment.summary}>
        {(summary) => (
          <text fg={theme.text.base} wrapMode="word" paddingLeft={1} onMouseUp={openViewer}>
            {summary()}
          </text>
        )}
      </Show>
      <Show when={props.attachment.file_path}>
        {(path) => (
          <text fg={theme.text.muted} wrapMode="none" truncate paddingLeft={1} onMouseUp={openViewer}>
            {path()}
          </text>
        )}
      </Show>
      <box flexDirection="row" flexWrap="wrap" gap={2} paddingLeft={1} marginTop={0}>
        <For each={buttons()}>
          {(button, index) => (
            <box onMouseUp={() => openAction(index())}>
              <text
                fg={
                  busy() === index()
                    ? theme.text.feedback.warning.base
                    : button.style === "primary"
                      ? theme.text.feedback.info.base
                      : theme.text.base
                }
                attributes={button.style === "primary" ? TextAttributes.BOLD : undefined}
              >
                {busy() === index() ? "…" : `[${index() + 1}] ${button.label}`}
              </text>
            </box>
          )}
        </For>
        <box onMouseUp={openWeb}>
          <text fg={theme.text.muted}>{WORKSPACE_ICONS.external}</text>
        </box>
      </box>
    </box>
  )
}
