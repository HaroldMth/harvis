#!/usr/bin/env python3
"""Install the HARVIS attachment-card step into a checked-out TUI source tree.

The rebrand patch is a `git apply` file; this step installs the attachment
helpers/UI plus idempotent hooks in GenericTool, Execute, and GroupView so cards
render visibly both when collapsed inside `+ N thoughts, M tools` and when expanded.

  python3 tui/patches/apply-attachment-cards.py <source-tree>
"""

from __future__ import annotations

import pathlib
import shutil
import sys

HERE = pathlib.Path(__file__).resolve().parent
ASSETS = HERE / "attachment-cards"

FILES = {
    "packages/tui/src/util/attachment.ts": "util-attachment.ts",
    "packages/tui/src/component/attachment-card.tsx": "component-attachment-card.tsx",
}

INDEX = "packages/tui/src/routes/session/index.tsx"
GROUP_VIEW = "packages/tui/src/routes/session/group-view.tsx"

IMPORT_ANCHOR = 'import { DialogExecute } from "./dialog-execute"'
IMPORTS = (
    IMPORT_ANCHOR
    + '\nimport { AttachmentCard } from "../../component/attachment-card"'
    + '\nimport { extractToolAttachments, splitAttachment } from "../../util/attachment"'
)

OLD_HEAD = """function GenericTool(props: ToolProps) {
  const theme = useTheme()
  const output = createMemo(() => stripAnsi(props.output?.trim() ?? ""))
  const input = createMemo(() => Object.entries(props.input))
  const [expanded, setExpanded] = createSignal(false)
  const expandable = createMemo(() => input().length > 0 || output().length > 0)
  const loading = createMemo(() => props.part.state.status === "streaming" || props.part.state.status === "running")

  return (
    <>
"""

NEW_HEAD = """function GenericTool(props: ToolProps) {
  const theme = useTheme()
  const parsed = createMemo(() => splitAttachment(stripAnsi(props.output?.trim() ?? "")))
  const attachments = createMemo(() => extractToolAttachments(props.part.state))
  const output = createMemo(() => parsed().text)
  const input = createMemo(() => Object.entries(props.input))
  const [expanded, setExpanded] = createSignal(false)
  const expandable = createMemo(() => input().length > 0 || output().length > 0)
  const loading = createMemo(() => props.part.state.status === "streaming" || props.part.state.status === "running")

  return (
    <>
      <For each={attachments()}>{(card) => <AttachmentCard attachment={card} />}</For>
"""

OLD_EXEC = """function Execute(props: ToolProps) {
  const ctx = use()
  const theme = useTheme()
  const dialog = useDialog()
  const isLoading = createMemo(() => props.part.state.status === "streaming" || props.part.state.status === "running")
  const calls = createMemo(() => executeCalls(props.metadata.toolCalls))
  // One block per change a script made, in order; a change past the size cap or to a binary file has no patch.
  const files = createMemo(() => parseScriptChanges(props.metadata.files))
  const output = createMemo(() => stripAnsi(props.output?.trim() ?? ""))"""

NEW_EXEC = """function Execute(props: ToolProps) {
  const ctx = use()
  const theme = useTheme()
  const dialog = useDialog()
  const isLoading = createMemo(() => props.part.state.status === "streaming" || props.part.state.status === "running")
  const calls = createMemo(() => executeCalls(props.metadata.toolCalls))
  // One block per change a script made, in order; a change past the size cap or to a binary file has no patch.
  const files = createMemo(() => parseScriptChanges(props.metadata.files))
  const parsed = createMemo(() => splitAttachment(stripAnsi(props.output?.trim() ?? "")))
  const execAttachments = createMemo(() => extractToolAttachments(props.part.state))
  const output = createMemo(() => parsed().text)"""

OLD_EXEC_END = """      <Show when={files().length > 0}>
        <box marginTop={1}>
          <PatchedFiles files={files()} />
        </box>
      </Show>
    </>
  )
}"""

NEW_EXEC_END = """      <Show when={files().length > 0}>
        <box marginTop={1}>
          <PatchedFiles files={files()} />
        </box>
      </Show>
      <For each={execAttachments()}>{(card) => <AttachmentCard attachment={card} />}</For>
    </>
  )
}"""

GV_IMPORT_ANCHOR = 'import { reasoningSummary } from "../../context/thinking"'
GV_IMPORTS = (
    GV_IMPORT_ANCHOR
    + '\nimport stripAnsi from "strip-ansi"'
    + '\nimport { AttachmentCard } from "../../component/attachment-card"'
    + '\nimport { extractToolAttachments, type AttachmentRecord } from "../../util/attachment"'
)

GV_GROUP_ANCHOR = """            <Show when={expanded() && tools().length > 0}>{children("tool")}</Show>
            <Show when={!props.imagesOutside}>{props.images(tools)}</Show>"""
GV_GROUP_NEW = """            <Show when={expanded() && tools().length > 0}>{children("tool")}</Show>
            <Show when={!expanded()}>
              <CollapsedAttachments tools={tools()} />
            </Show>
            <Show when={!props.imagesOutside}>{props.images(tools)}</Show>"""

GV_ACTIVITY_ANCHOR = """      <PendingEntries {...props} entries={entries()} />
    </GroupAnchor>
  )
}"""
GV_ACTIVITY_NEW = """      <Show when={!disclosure.expanded()}>
        <CollapsedAttachments tools={tools()} />
      </Show>
      <PendingEntries {...props} entries={entries()} />
    </GroupAnchor>
  )
}

/** Attachment cards inside a collapsed group, where tool output is hidden. */
function CollapsedAttachments(props: { tools: readonly ToolRef[] }) {
  const attachments = createMemo(() => {
    const out: AttachmentRecord[] = []
    const seen = new Set<string>()
    for (const tool of props.tools) {
      for (const att of extractToolAttachments(tool.part.state)) {
        const key = att.id || `${att.file_path ?? ""}|${att.title}`
        if (!seen.has(key)) {
          seen.add(key)
          out.push(att)
        }
      }
    }
    return out
  })
  return <For each={attachments()}>{(attachment) => <AttachmentCard attachment={attachment} />}</For>
}"""


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: apply-attachment-cards.py <source-tree>", file=sys.stderr)
        return 2
    root = pathlib.Path(sys.argv[1]).resolve()
    if not (root / "packages/tui").is_dir():
        print(f"not a TUI source tree: {root}", file=sys.stderr)
        return 2

    for target, asset in FILES.items():
        dest = root / target
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ASSETS / asset, dest)

    # 1. session/index.tsx: GenericTool + Execute
    index = root / INDEX
    text = index.read_text(encoding="utf-8")
    changed = False

    if "component/attachment-card" not in text:
        if IMPORT_ANCHOR not in text:
            print(f"import anchor missing in {INDEX}", file=sys.stderr)
            return 1
        text = text.replace(IMPORT_ANCHOR, IMPORTS, 1)
        changed = True

    if "<AttachmentCard" not in text:
        if OLD_HEAD not in text:
            print(f"GenericTool block not found in {INDEX}", file=sys.stderr)
            return 1
        text = text.replace(OLD_HEAD, NEW_HEAD, 1)
        changed = True

    if "execAttachments" not in text:
        if OLD_EXEC not in text or OLD_EXEC_END not in text:
            print(f"Execute block not found in {INDEX}", file=sys.stderr)
            return 1
        text = text.replace(OLD_EXEC, NEW_EXEC, 1)
        text = text.replace(OLD_EXEC_END, NEW_EXEC_END, 1)
        changed = True

    if "extractToolAttachments" not in text:
        text = text.replace(
            'import { splitAttachment } from "../../util/attachment"',
            'import { extractToolAttachments, splitAttachment } from "../../util/attachment"',
            1,
        )
        text = text.replace(
            '  const attachment = createMemo(() => parsed().attachment)\n',
            '  const attachments = createMemo(() => extractToolAttachments(props.part.state))\n',
            1,
        )
        text = text.replace(
            '      <Show when={attachment()}>{(card) => <AttachmentCard attachment={card()} />}</Show>',
            '      <For each={attachments()}>{(card) => <AttachmentCard attachment={card} />}</For>',
            1,
        )
        text = text.replace(
            '  const execAttachments = createMemo(() => parsed().attachments)',
            '  const execAttachments = createMemo(() => extractToolAttachments(props.part.state))',
            1,
        )
        changed = True

    if changed:
        index.write_text(text, encoding="utf-8")

    # 2. session/group-view.tsx: CollapsedAttachments (exploration + activity groups)
    gv = root / GROUP_VIEW
    gtext = gv.read_text(encoding="utf-8")
    gchanged = False
    if "component/attachment-card" not in gtext:
        if GV_IMPORT_ANCHOR not in gtext:
            print(f"import anchor missing in {GROUP_VIEW}", file=sys.stderr)
            return 1
        gtext = gtext.replace(GV_IMPORT_ANCHOR, GV_IMPORTS, 1)
        gchanged = True

    if "CollapsedAttachments" not in gtext:
        if GV_GROUP_ANCHOR not in gtext or GV_ACTIVITY_ANCHOR not in gtext:
            print(f"group anchors missing in {GROUP_VIEW}", file=sys.stderr)
            return 1
        gtext = gtext.replace(GV_GROUP_ANCHOR, GV_GROUP_NEW, 1)
        gtext = gtext.replace(GV_ACTIVITY_ANCHOR, GV_ACTIVITY_NEW, 1)
        gchanged = True
    elif "extractToolAttachments" not in gtext:
        # Upgrade earlier CollapsedAttachments to use extractToolAttachments (escaped Code Mode + metadata.toolCalls).
        gtext = gtext.replace(
            'import { splitAttachment, type AttachmentRecord } from "../../util/attachment"',
            'import { extractToolAttachments, type AttachmentRecord } from "../../util/attachment"',
            1,
        )
        idx_fn = gtext.find("function CollapsedAttachments")
        if idx_fn != -1:
            idx_end = gtext.find("\n}", idx_fn)
            if idx_end != -1:
                new_block = """function CollapsedAttachments(props: { tools: readonly ToolRef[] }) {
  const attachments = createMemo(() => {
    const out: AttachmentRecord[] = []
    const seen = new Set<string>()
    for (const tool of props.tools) {
      for (const att of extractToolAttachments(tool.part.state)) {
        const key = att.id || `${att.file_path ?? ""}|${att.title}`
        if (!seen.has(key)) {
          seen.add(key)
          out.push(att)
        }
      }
    }
    return out
  })
  return <For each={attachments()}>{(attachment) => <AttachmentCard attachment={attachment} />}</For>
}"""
                gtext = gtext[:idx_fn] + new_block + gtext[idx_end + 2:]
                gchanged = True

    if "toolDisplayContent" not in gtext:
        gtext = gtext.replace(
            'import { extractToolAttachments, type AttachmentRecord } from "../../util/attachment"',
            'import { extractToolAttachments, type AttachmentRecord } from "../../util/attachment"\nimport { toolDisplayContent } from "../../util/tool-display"',
            1,
        )
        gchanged = True

    if gchanged:
        gv.write_text(gtext, encoding="utf-8")

    print("[build] attachment cards installed" if (changed or gchanged) else "[build] attachment cards already installed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
