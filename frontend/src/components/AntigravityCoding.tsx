import { useEffect, useState, type FormEvent } from "react"
import { api, formatCodingError, getSelectedRuntimePolicy, type CodingAntigravityStatus, type CodingTaskRecord } from "../api"

type Edit = { path: string; beforeSha256: string | null; content: string }
type TextResult = { model: string; response: string }
type CodeResult = { model: string; task_id: string; summary: string; edits: Edit[]; applied: false }

export function AntigravityCoding({
  status,
  task,
}: {
  status?: CodingAntigravityStatus
  task?: CodingTaskRecord | null
}) {
  const [model, setModel] = useState("gemini-4-neon-medium")
  const [mode, setMode] = useState<"generate" | "propose">("generate")
  const [prompt, setPrompt] = useState("")
  const [files, setFiles] = useState("")
  const [newFiles, setNewFiles] = useState("")
  const [consent, setConsent] = useState(false)
  const [busy, setBusy] = useState(false)
  const [result, setResult] = useState<TextResult | CodeResult | null>(null)
  const [applied, setApplied] = useState<string[]>([])
  const [error, setError] = useState("")
  const [runtimePolicy, setRuntimePolicy] = useState(getSelectedRuntimePolicy)
  const localOnly = runtimePolicy === "local-only"
  const canSend = status?.available && !localOnly
  useEffect(() => {
    const refresh = () => { setRuntimePolicy(getSelectedRuntimePolicy()); setConsent(false) }
    window.addEventListener("storage", refresh)
    return () => window.removeEventListener("storage", refresh)
  }, [])
  const active = task?.status === "active" && !task.cleaned_up
  const list = (value: string) => value.split(/\r?\n/).map((part) => part.trim()).filter(Boolean)

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const policy = getSelectedRuntimePolicy()
    if (!canSend || policy === "local-only" || !consent || busy || !prompt.trim()) return
    if (mode === "propose" && (!active || !task)) return
    setBusy(true)
    setError("")
    setResult(null)
    setApplied([])
    setConsent(false)
    try {
      const selection = mode === "propose" && task
        ? { task_id: task.task_id, files: list(files), new_files: list(newFiles) }
        : {}
      const response = await api<TextResult | CodeResult>(`/api/coding/antigravity/${mode}`, {
        method: "POST",
        body: JSON.stringify({ prompt, model, consent_send_to_google: true, runtime_policy: policy, ...selection }),
      })
      setResult(response)
    } catch (err) {
      setError(formatCodingError(err))
    } finally {
      setBusy(false)
    }
  }

  async function applyEdit(edit: Edit, code: CodeResult) {
    if (busy || !active || task?.task_id !== code.task_id || applied.includes(edit.path)) return
    if (!window.confirm(`Apply ${edit.path} to this isolated coding task? Nothing will be committed or merged.`)) return
    setBusy(true)
    setError("")
    try {
      const response = await api<{ applied: boolean }>("/api/coding/antigravity/apply", {
        method: "POST",
        body: JSON.stringify({
          task_id: code.task_id,
          path: edit.path,
          before_sha256: edit.beforeSha256,
          content: edit.content,
          confirmed: true,
        }),
      })
      if (response.applied) setApplied((previous) => [...previous, edit.path])
    } catch (err) {
      setError(formatCodingError(err))
    } finally {
      setBusy(false)
    }
  }

  return (
    <details className="card" style={{ marginBottom: 16 }}>
      <summary><strong>Gemini 4 Neon / Antigravity</strong></summary>
      <p className="lede">{localOnly ? "Your runtime policy stays on this PC." : status?.detail || "Checking the local Antigravity bridge."}</p>
      <p>Runs on your existing Antigravity account. Nothing is sent to Google until you approve the contents for this request. Do not include passwords, tokens, or private case data.</p>
      <form className="coding-form" onSubmit={(event) => void submit(event)}>
        <label>
          Model{" "}
          <select value={model} disabled={busy} onChange={(event) => setModel(event.target.value)}>
            {(status?.models || [model]).map((id) => <option value={id} key={id}>{id}</option>)}
          </select>
        </label>
        <label>
          Task type{" "}
          <select value={mode} disabled={busy} onChange={(event) => { setMode(event.target.value === "propose" ? "propose" : "generate"); setConsent(false) }}>
            <option value="generate">Use only the text I enter</option>
            <option value="propose" disabled={!active}>Propose changes to selected worktree files</option>
          </select>
        </label>
        {!active && <p className="lede">Open an active isolated coding task to select files for an edit proposal.</p>}
        <label>
          Instructions and context
          <textarea value={prompt} maxLength={128000} rows={5} disabled={busy} onChange={(event) => { setPrompt(event.target.value); setConsent(false) }} />
        </label>
        {mode === "propose" && (
          <>
            <label>
              Existing file paths to share (one per line)
              <textarea value={files} rows={3} disabled={busy} placeholder="src/example.py" onChange={(event) => { setFiles(event.target.value); setConsent(false) }} />
            </label>
            <label>
              Optional new file paths (one per line)
              <textarea value={newFiles} rows={2} disabled={busy} placeholder="tests/test_example.py" onChange={(event) => { setNewFiles(event.target.value); setConsent(false) }} />
            </label>
          </>
        )}
        <label>
          <input type="checkbox" checked={consent} disabled={busy || !canSend} onChange={(event) => setConsent(event.target.checked)} />{" "}
          Send these instructions{mode === "propose" ? " and selected file contents" : ""} to Google Antigravity.
        </label>
        <button className="btn" type="submit" disabled={!canSend || !consent || busy || !prompt.trim()}>{busy ? "Working…" : "Run Neon"}</button>
      </form>
      {error && <p className="coding-banner bad" role="alert">{error}</p>}
      {result && <p><strong>{result.model}</strong></p>}
      {result && "response" in result && <pre style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>{result.response}</pre>}
      {result && "edits" in result && (
        <>
          <p>{result.summary}</p>
          {result.edits.map((edit) => (
            <details key={edit.path}>
              <summary>{edit.path}</summary>
              <pre style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>{edit.content}</pre>
              <button type="button" className="btn secondary" disabled={busy || applied.includes(edit.path)} onClick={() => void applyEdit(edit, result)}>
                {applied.includes(edit.path) ? "Applied locally" : "Apply this file in worktree"}
              </button>
            </details>
          ))}
          <p className="lede">Run tests independently before completing the coding task. No commit, push, or merge is performed here.</p>
        </>
      )}
    </details>
  )
}