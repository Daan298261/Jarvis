# Gemini 4 Neon / Antigravity in ANZU

Open **Coding isolation → Gemini 4 Neon / Antigravity**. Leave the default **Auto**, or force the loaded local model or Neon Medium, High,
or XHigh. Local First and Cost Optimized use a loaded loopback model when
possible; Best Result tries the configured Neon subscription first. Auto can
fall back to the other permitted route, never to paid API providers. An
explicit model selection never silently changes providers. The app shows
which model actually answered. Text mode uses only the current instructions
and pasted context. For file edits, first open an active ANZU coding task: select the exact
project-relative file paths you want to send, inspect Neon's proposal, then
confirm each change you wish to apply in that task's worktree. Run your own
verification before using the existing completion and approval controls. This
provider does not commit, push, merge, or run the model's commands.

The display is **Configured** when the executable and bridge exist; submitting
checks Antigravity login and quota. Requests use the existing Antigravity login
on the ANZU host. Automatic routing is scoped to the owner Coding workbench;
it is not enabled for ordinary chat, private history, or scheduled jobs.
Neither chat history, repository contents outside the stated scope, nor project
files in text-only mode are sent. Do not select any sensitive files or paste
credentials. The authenticated run button is the only model-invocation step;
there is no separate per-request consent dialog. Common credential patterns
are rejected before any remote call. Selected source bytes are checked and
copied into a disposable snapshot before the bridge can read them; files not
explicitly named are never staged. Live project file changes still need review
and individual Apply approval.
The Models / Runtime Profiles option Stay on this PC (local-only) blocks
cloud requests in the Coding UI and on the server; loaded local text remains available. Set ANZU_OFFLINE=1 on
the backend for a server-wide block; the backend also checks an offline,
local-only or grid-down execution mode and ANZU's Internet permission. These controls block cloud generation. Local application of an already reviewed proposal
does not generate another cloud request.

The default bridge is ~/agent-tools/antigravity-bridge/bridge.mjs. A trusted
administrator can override it with an absolute ANZU_ANTIGRAVITY_BRIDGE path
before ANZU starts. Node.js and the signed-in Antigravity CLI must be available
to the operating-system account running ANZU.

## Isolated preview on VRPC

In a dedicated integration checkout, build with npm ci and npm run build from
frontend. Do not set JARVIS_ROOT to the currently installed app. Set it to this
checkout and run from its root:

    $env:JARVIS_ROOT = (Get-Location).Path
    $env:PYTHONPATH = "$env:JARVIS_ROOT\backend"

Initialize this preview's isolated database before starting uvicorn. Use this PowerShell-friendly
form. The setup marker is for the preview checkout only; it avoids an onboarding redirect without installing models:

    @'
    import asyncio
    from app.db.session import init_db, dispose_database_engine
    from app.setup_state import save_setup_state
    async def init():
        await init_db()
        await dispose_database_engine()
    asyncio.run(init())
    save_setup_state({"completed": True, "current_step": "done"})
    '@ | python -

Then start the preview and open http://127.0.0.1:4879/coding on that computer:

    python -m uvicorn app.main:app --host 127.0.0.1 --port 4879 --lifespan off

The loopback UI prepares its own desktop session at this origin; no existing
owner key or browser login needs to be copied. Antigravity uses the existing
local Google login of the Windows user running this backend. The separate port and
checkout leave the installed ANZU backend alone. Disabling app lifespan
avoids running the preview's background services or production scheduler.
For a release, integrate this commit through review and the standard ANZU
release process. Keep the existing Antigravity login and bridge available
under the installed backend's Windows user; there is no provider secret to
bundle into the release.

## Validation

- python -m pytest -q tests/test_coding_antigravity.py tests/test_coding.py
- frontend: npm run build
- python scripts/smoke_antigravity.py --live (two short synthetic Google calls,
  no user project data; verifies auth, text, file proposal, owner apply, and
  that the synthetic source repository is unchanged.)