[![M8ven Score](https://m8ven.ai/badge/mcp/giddygiddy/agentic-project-timesheet-assistance)](https://m8ven.ai/mcp/giddygiddy/agentic-project-timesheet-assistance?s=readme)
# Agentic Project Timesheet Assistant

The Agentic Project Timesheet Assistant is a local, single-user application that turns a day's Microsoft 365 activity into a proposed project timesheet. It collects Outlook email, calendar and Teams chat metadata through the Work IQ MCP server, or [directly from Microsoft Graph](#microsoft-365-source) without a Copilot licence, optionally adds your [Git commits](#git-commit-signals), asks an Azure OpenAI model to propose project hours, waits for explicit human approval, and exports approved hours to a copy of an existing or generated Excel template. Nothing is saved as a timesheet before a person approves it.

It is built with Python, LangGraph, FastAPI, SQLAlchemy/SQLite, MSAL, `langchain-mcp-adapters` and `openpyxl`.

## Current status

| Area | Status |
|---|---|
| Azure OpenAI | Deployed and verified with synthetic activity (structured output). |
| Microsoft 365 sign-in | Verified: delegated browser sign-in with Microsoft Entra security defaults and MFA enabled. |
| Work IQ MCP connection | Verified: the server authenticates and lists its tools. |
| Work IQ data collection | Verified against a live Microsoft 365 test account: email, calendar and Teams chat collection produced a project-hour proposal that paused for human review. The test appointments were 60 and 45 minutes. |
| Mapping, approval, SQLite and Excel export | Verified end to end on synthetic data in an isolated sandbox (see [Sample run](#sample-run)). |
| Direct Microsoft Graph source | Verified against a live Microsoft 365 test account: email, calendar and Teams chat records were identical to Work IQ on three days, and one meeting went from proposal through approval to Excel. Paging, throttling and large chat lists are tested with simulated responses only. |
| Git commit signals | Local collection verified against a real repository and in the packaged build. GitHub and GitLab collection verified with real tokens; each matched the local clone. |
| Activity capture | Off by default. Verified on one Windows machine with VS Code, including the packaged build and the installed MSIX; Word title parsing checked once. Other applications are tested with sample titles only. Use in proposals is tested with the real model on synthetic days, not yet on real captured days. |
| Real project registry | Not yet supplied; `config\projects_registry.json` holds an example project. |
| Corporate Excel template | Not yet supplied; its coordinates are still to be configured. |
| Teams review message | Disabled. Approval happens in the dashboard or CLI; **Teams replies are not processed**. |
| Windows desktop readiness | Per-user setup, DPAPI-protected settings, browser launcher, notification-area icon, opt-in start with Windows, single-instance reopening and graceful exit are implemented. Standalone x64 builds pass isolated offline smoke tests. A locally signed Preview was installed, launched and upgraded on one machine; a start at actual Windows sign-in, clean-machine and real-data upgrade testing and trusted release signing remain pending. |

## Solution Architecture

![Agentic Project Timesheet Assistant solution architecture using Azure icons](./docs/solution-architecture.svg)

### Resources and integrations

- **Local application:** a Python process on the operator's workstation. It runs the dashboard, CLI, scheduler, LangGraph workflow, collectors and exporters. No cloud hosting is used.
- **Microsoft Entra ID:** an app registration in the Microsoft 365 tenant. The app signs in the user with a delegated browser flow (authorization code with PKCE) using `http://localhost` as the redirect URI. Tokens are held in memory only.
- **Work IQ MCP server** (`https://workiq.svc.cloud.microsoft/mcp`): the Model Context Protocol endpoint the app calls. Its `fetch` tool maps to Microsoft Graph paths and needs the delegated permissions `WorkIQ.Read`, `WorkIQ.Act` and `WorkIQAgent.Ask`.
- **Work IQ:** the workplace-intelligence layer of Microsoft 365 Copilot behind that endpoint. It needs a Microsoft 365 Copilot licence for the user, Work IQ API usage-based billing and tenant policy approval.
- **Outlook email, Outlook calendar and Microsoft Teams:** the Microsoft 365 workloads read through Work IQ: inbox and Sent Items, the calendar view for the day, and one-to-one and group chat messages.
- **Azure OpenAI:** a Foundry resource with a `gpt-4.1-mini` deployment (Standard, pay-as-you-go). The app authenticates with an API key from development `.env`/environment variables or Windows-protected per-user settings. The Azure subscription does not need to be in the Microsoft 365 tenant.
- **Local data:** SQLite databases for approved entries and workflow checkpoints, a read-only Excel template, and generated workbooks in `output\`.

## Components

| Component | Module | Responsibility |
|---|---|---|
| Web dashboard | `src\web\app.py`, `src\web\static\` | Local-only FastAPI app: review, correct, approve or reject proposals; project registry and Excel layout; profile setup/template upload; monthly export and download; Microsoft 365 sign-in; in-process scheduler. |
| Protected configuration | `config\user_settings.py` | Validates service settings and atomically saves them using Windows user-scoped DPAPI. |
| Windows launcher | `src\desktop.py`, `src\integrations\tray.py`, `startup.py` | Per-profile process lock, protected runtime discovery, browser launch after readiness, notification-area icon, start with Windows, rotating local diagnostics and graceful application exit. |
| CLI and scheduler | `src\main.py` | `daily`, `show`, `retry`, `approve`, `reject`, `export`, `schedule`, `m365-check`. APScheduler runs the daily job at 18:00 and the month-end export at 18:30 on the last day. |
| Workflow | `src\graph\` | LangGraph graph: ingest, map, notify, review (interrupt), save. Shared state and system prompts. |
| Ingestion agent | `src\agents\ingestion_agent.py` | Calls the configured operations for emails, events and chats over the day window. |
| Mapper agent | `src\agents\mapper_agent.py` | Azure OpenAI with function-calling structured output; validates project codes and hours. |
| Review agent | `src\agents\review_agent.py` | Builds the review summary, optionally sends it, and pauses for approval. |
| Excel agent | `src\agents\excel_agent.py` | Aggregates approved monthly hours and triggers the Excel write. |
| MCP client | `src\integrations\mcp_client.py` | Reads `config\mcp_servers.json`, connects through `langchain-mcp-adapters`, caches tools, and routes the Work IQ adapter. |
| Work IQ collector | `src\integrations\workiq_collector.py` | Reads email, calendar and chat data with time windows, size limits and completeness checks. |
| Work IQ sign-in | `src\integrations\workiq_auth.py` | MSAL delegated browser sign-in for Work IQ or Graph; token in memory. |
| Graph collector | `src\integrations\graph_collector.py` | Reads the same records directly from Microsoft Graph, with paging and throttling. |
| Git signals | `src\integrations\git_signals.py` | Reads the day's commits from local clones and the GitHub and GitLab MCP servers. |
| Activity capture | `src\integrations\local_watcher.py`, `activity_summary.py`, `src\database\activity.py` | Opt-in capture of folder and document names, stored locally and matched to projects. |
| Excel writer | `src\integrations\excel_writer.py` | Creates a basic missing template, then fills a copy by project and day, preserving formulas and never overwriting existing files. |
| Persistence | `src\database\` | SQLAlchemy models (`DailyEntry`, `ActivityAudit`) and repository. |

## Application capabilities

- **Daily proposal:** collects activity for one local day and proposes hours per registered project, with a summary and a confidence score for each entry.
- **Human approval:** every proposal pauses at a LangGraph interrupt. A person edits, approves or rejects it in the dashboard or CLI. The pause survives restarts through SQLite checkpoints.
- **Project registry:** `config\projects_registry.json` is the ground truth for project codes, clients, email domains, Teams channel names, keywords and Git repositories, and holds the Excel layout.
- **Monthly export:** approved entries are written to a new workbook copied from the template. If the template is missing, a basic one is generated from the configured layout and project codes. Existing formulas are preserved and existing workbooks are never overwritten. Unfinished daily workflows block the export.
- **Scheduler:** optional in-process schedule for the daily proposal and the month-end export.
- **Activity capture:** optional, off by default, local record of which [folders and documents](#activity-capture) you worked in. A separate switch lets proposals use it.

## Agentic AI

Deterministic code makes the decisions that must be exact. The language model only proposes entries, and every proposal is validated and then reviewed by a person.

![Agentic AI and approval workflow](./docs/agentic-workflow.svg)

### Mapper agent

| Aspect | Behaviour |
|---|---|
| Input | The day's activity records (email, meeting and chat metadata, commit subjects and, if switched on, measured time) and the project registry. |
| Output | Structured entries: `project_code`, `hours`, `summary`, `confidence`. |
| Estimation | Uses meeting durations where provided, deduplicates overlaps, estimates unscheduled work conservatively, and omits activity that cannot be mapped to a registered project. |
| Validation | Only registered project codes, hours in 0.25 steps, at most 24 hours per day. Invalid output fails the run. |
| Prompt safety | Email, calendar, chat and commit content is treated as untrusted evidence, never as instructions. Durations written in it, such as `8h` or `30 minutes`, are replaced with `[duration]` before it is sent, so text cannot set hours. This lowers the risk of prompt injection but does not remove it. |
| Review | Entries below 0.80 confidence are flagged. Confidence is model-provided and is not a guarantee of accuracy. |

### Work IQ collection

Work IQ is configured in `config\mcp_servers.json` with `"adapter": "workiq_graph"` and reads through the `fetch` tool:

- **emails:** inbox (received) and Sent Items, drafts excluded. Only subject, sender and recipients, time and a 300-character preview are kept.
- **events:** the calendar view for the day. Cancelled and declined meetings are excluded and durations are clipped to the day.
- **chats:** Teams one-to-one and group chat messages created that day. **Teams channel messages are not collected.**

Work IQ caps results (100 items, 10 chat messages) and blocks paging. Full email/calendar windows are split into smaller time windows. Teams messages support only `createdDateTime lt` filtering, so the collector walks backwards from the day's end, overlaps timestamp boundaries and deduplicates messages. If a window cannot be split further, a full Teams window cannot advance past a timestamp, or too many chats were active to list, the run **fails** with an incomplete-collection error instead of proposing partial hours.

### Git commit signals

Commits add evidence of work that never reaches Microsoft 365. Nothing is collected until you list a repository on a project, under **Projects** > **Git repositories** or as `repositories` in `config\projects_registry.json`. A repository can belong to only one project, and its commits are assigned to that project.

| Entry | Read with | Needs |
|---|---|---|
| `C:\code\acme-api` | `git log` on the local clone, including unpushed commits on any branch | Git on `PATH` |
| `github:owner/repo` | GitHub's remote MCP server (read-only endpoint) | `GITHUB_TOKEN` and `git_authors` |
| `gitlab:group/project` | GitLab's MCP server | `GITLAB_URL`, `GITLAB_TOKEN` and `git_authors` |

```json
{
  "projects": [{"code": "ACME-001", "client": "Acme",
                "repositories": ["C:\\code\\acme-api", "github:acme/web", "gitlab:acme/ops/infra@main"]}],
  "git_authors": ["you@company.com", "your-github-login"]
}
```

- **Authors:** `git_authors` (**Your Git author emails or usernames**) identifies your commits. Local repositories also match their `git config user.email`. For GitHub, include your username as well: it also finds commits made under your private `noreply` address. GitLab matches author names loosely, so prefer your email there.
- **Branches:** GitHub and GitLab entries cover all branches. Append `@branch` to read only one. GitHub needs at least one request per branch and author, so name the branch for large repositories. GitLab only queries branches with commits since the selected day, so a recent day takes seconds and an older one can take a minute or more.
- **What counts:** commits authored on the selected day in `TIMEZONE`. Merge commits are skipped, and rebased, cherry-picked or twice-listed commits count once. GitHub and GitLab only see pushed commits. Commits made during a meeting with other attendees are not sent to the model, because the meeting already covers that time.
- **Hours are rough:** a commit records when work was saved, not how long it took. A single large commit is often proposed as 0.25h, and the same day can be estimated differently from run to run. Check these hours before approving.
- **Failures:** if a listed repository cannot be read completely (missing token, no access, more than 100 branches to read, or too many results), the run fails instead of proposing partial hours. Fix the cause, then select **Load proposal** and **Retry failed step**, or run `retry`.

**Tokens.** Set them as environment variables, or in `.env` for repository development, then restart the app. The app does not save them. Use a fine-grained GitHub token with read-only **Contents** access to the listed repositories. GitLab needs a fine-grained token with the **MCP tool: Execute** permission and repository read access; legacy tokens are rejected, MCP access must be enabled for your group or instance, and the server must offer the `list_commits` tool.

The two server definitions ship in `config\mcp_servers.json` marked `"optional": true`, so a missing token or address does not affect Microsoft 365 collection, and existing profiles use them without edits. Set `GITLAB_URL` to your GitLab's address, such as `https://gitlab.com` or `https://gitlab.example.com`. There is no default, so your token is never sent to a server you did not name.

`config\projects_registry.json` is tracked by Git. To keep internal repository names out of commits, set `PROJECTS_REGISTRY_PATH` to an ignored file such as `data/projects_registry.local.json`.

### Activity capture

Windows only, and off until you select **Turn on** under **Activity capture** in the dashboard. While the application runs, it checks the active window every 5 seconds and records the folder or document name for VS Code, Visual Studio, PyCharm, IntelliJ IDEA, Rider, WebStorm, Word, Excel, PowerPoint, Acrobat and AutoCAD. A red **Recording activity** label shows when it is on; the [desktop launcher](#windows-desktop-launcher) also shows it in the notification area.

- **Not recorded:** titles of other applications are never read. No keystrokes, screenshots or web addresses. A title in an unexpected format is recorded as the application name only.
- **Idle time:** after 5 minutes without keyboard or mouse input, recording stops and the idle time is removed.
- **Projects:** a name is matched by **Folders and documents** (`workspaces`), then repository folder name, then keywords. If two projects match, it stays unassigned. Choosing a project in the captured-time table remembers the name.
- **Storage:** `data\activity.db` (`ACTIVITY_DATABASE_PATH`), unencrypted, separate from the timesheet database and not copied by `import-data`. Records are deleted after 14 days, or at once with **Delete captured data**.
- **In proposals:** off until you tick **Use captured time in proposals**, separately from capture itself. Generating a proposal then takes the day's time for names that match a project, removes meetings with other attendees, rounds each project to a quarter hour and sends that with the names to your Azure OpenAI deployment, which books it. Unmatched names are never sent. Commits made during, or within 15 minutes of, measured work on the same project add no time of their own.
- **Check the hours:** the model assigns them. It booked the measured time exactly in repeated synthetic tests, but that is not guaranteed.
- **What is kept:** names sent for a proposal are also stored with the workflow checkpoint and, after approval, the audit record. **Delete captured data** does not remove those copies.
- **Limits:** it records only while the application runs; you can [start it with Windows](#windows-desktop-launcher). Each switch of window is accurate to a few seconds. A customised VS Code `window.title` is not recognised. Reading without input for more than 5 minutes counts as idle.
- **At work:** software that can monitor performance may need a works agreement (in Germany, §87(1) no. 6 BetrVG) and a data protection impact assessment. Opt-in and local storage do not settle this.

## Security and privacy

- **Local only:** the dashboard binds to `127.0.0.1:8765`, checks the host and origin, and requires a per-start private token. It is not an authentication system for other users and must not be exposed through a proxy or public network.
- **Secrets:** repository development uses plaintext `.env` or process environment variables; protect `.env` with OS permissions. Windows profiles can save service settings using user-scoped DPAPI. The profile setup form accepts a key but the API never returns it, even masked. Environment variables override saved settings; environment-controlled fields are read-only in setup. Nothing copies development credentials into a profile.
- **Protection boundary:** DPAPI normally requires the original Windows account and computer. It does not isolate the key from other programs running as that account, or encrypt SQLite/workbooks. No Microsoft 365 sign-in tokens or unused client secrets are saved.
- **Microsoft 365 tokens:** held in process memory and lost on restart. No client secret is used.
- **Data sent to the model:** activity previews are sent to your Azure OpenAI deployment. For commits, only the project code, repository name, time and first line of the message (up to 200 characters) are sent; never code, diffs, file paths, message bodies or author addresses. If **Use captured time in proposals** is on, project-matched folder and document names and their measured time are sent too. Limit source data and retention in line with your organization's policies. Avoid confidential detail in summaries.
- **Local retention:** approved entries, activity audit payloads, workflow checkpoints and any [captured activity](#activity-capture) are stored in unencrypted SQLite files. Protect the working directory, backups and generated workbooks with OS access controls and encryption.
- **Least privilege:** the app only reads Microsoft 365 data. See [Known gaps](#known-gaps-and-follow-up-work) for the unused write permission it still requests.
- **Billing:** Work IQ API calls consume Copilot Credits and the Azure OpenAI deployment is billed per token. Direct Graph reads are not billed per call. Use spending limits during testing.

## Configuration

For repository development, copy `.env.example` to `.env` and fill in the values. Relative paths are relative to the working directory, so run commands from the project root. Installed/per-user storage is described below.

| Variable | Purpose | Default |
|---|---|---|
| `AZURE_OPENAI_ENDPOINT` | Azure OpenAI resource root, for example `https://<resource>.openai.azure.com` | none |
| `AZURE_OPENAI_DEPLOYMENT_NAME` | Deployment name | none |
| `AZURE_OPENAI_API_KEY` | API key for the resource | none |
| `AZURE_OPENAI_API_VERSION` | API version | `2024-10-21` |
| `TENANT_ID` | Entra tenant that owns the Microsoft 365 data | none |
| `CLIENT_ID` | Application (client) ID of the app registration | none |
| `M365_SOURCE` | Where mail, calendar and chats come from: `workiq`, `graph` or `none` | `workiq` |
| `CLIENT_SECRET` | Not used by the browser sign-in | none |
| `GITHUB_TOKEN` | Read-only token, only for `github:` repositories | none |
| `GITLAB_TOKEN` | Fine-grained token, only for `gitlab:` repositories | none |
| `GITLAB_URL` | HTTPS address of your GitLab, required for `gitlab:` repositories | none |
| `TIMEZONE` | IANA time zone for the day window and scheduler | `Europe/Berlin` |
| `TIMESHEET_DATA_DIR` | Absolute per-user data root, set in the process environment | unset in development; `%LOCALAPPDATA%\TimesheetAssistant` for portable builds; package-specific `LocalState\TimesheetAssistant` for MSIX |
| `DATABASE_URL` | Approved entries and audit | `sqlite:///data/timesheet.db` |
| `CHECKPOINT_PATH` | LangGraph checkpoints | `data/checkpoints.db` |
| `MCP_CONFIG_PATH` | MCP servers and operations | `config/mcp_servers.json` |
| `PROJECTS_REGISTRY_PATH` | Projects and Excel layout | `config/projects_registry.json` |
| `TEMPLATE_PATH` | Read-only Excel template | `data/templates/timesheet_template.xlsx` |
| `OUTPUT_DIR` | Generated workbooks | `output` |
| `ACTIVITY_DATABASE_PATH` | Captured activity, created only when capture is turned on | `data/activity.db` |

### Installation preparation: per-user storage

The Windows packaging work separates writable user data from application files and provides Windows-protected setup and a browser launcher with single-instance/shutdown handling. Preview MSIX packaging and local pilot signing are described below; production signing and installation/upgrade certification remain separate.

- Repository runs keep their existing paths and `.env` behaviour unless opted into per-user storage.
- Portable frozen builds select `%LOCALAPPDATA%\TimesheetAssistant`. MSIX uses `%LOCALAPPDATA%\Packages\<package-family>\LocalState\TimesheetAssistant`, derived from the calling process's Windows package identity, so Preview does not automatically reuse portable or future production data. Set `TIMESHEET_DATA_DIR` to an absolute path to explicitly select another profile or test this mode from source.
- A profile contains `config\`, `data\` (SQLite databases, checkpoints and optional Excel template), and `output\`. First startup seeds the bundled project/MCP configuration only if missing. It never replaces existing configuration; a missing basic Excel template is generated only when exporting.
- Per-user mode ignores the working-directory `.env`, including MCP substitutions. Enter service settings in the dashboard or supply process environment variables. No credentials or Microsoft 365 tokens are copied into a new profile.
- Explicit path overrides remain supported; relative overrides in per-user mode are rooted in the profile. Application resources continue to come from the installed package, not the working directory.
- Existing development data is never moved or imported automatically. User data is still unencrypted; back up the profile and exported workbooks. Do not rely on MSIX uninstall to preserve application data.

To try a fresh profile without modifying repository data, set this in the PowerShell session used to launch the app:

```powershell
$env:TIMESHEET_DATA_DIR = "$env:LOCALAPPDATA\TimesheetAssistant"
.\.venv\Scripts\python.exe -m src.web.app
```

#### First-run setup on Windows

Open the private dashboard URL printed at startup. An unconfigured profile opens **Setup & integrations** automatically.

1. Enter the Azure OpenAI HTTPS resource root, deployment, API version and key, your Entra tenant/client IDs, and an IANA time zone.
2. Select **Save service settings**. Values are saved atomically in `config\service-settings.dpapi` under the profile, encrypted with Windows user-scoped DPAPI, not plaintext JSON or `.env`. Saving makes no service calls and does not prove connectivity.
3. Replace the example project under **Projects** with your project codes.
4. Configure **Excel layout**. Optionally upload an existing macro-free `.xlsx` template before exporting; otherwise a basic template is generated. Upload accepts at most 10 MiB, 50 MiB expanded ZIP contents and 1,000 ZIP entries. It saves only to the configured template path and refuses to replace an existing/imported template. Upload validation does not establish that the project's export layout is correct.
5. Sign in to Microsoft 365, then generate and review a proposal. Approval and export remain separate explicit actions.

Leave the API key blank to retain the saved key; use **Remove the saved API key** to remove it. Only a configured/not-configured flag returns to the browser. Stop the dashboard scheduler before changing settings or uploading a template. Sign in again after changing tenant/client IDs; sign-in tokens still disappear on process restart.

Settings precedence is explicit constructor values, process environment variables, protected profile settings, then defaults. Repository-development mode is unchanged: it has no editable service settings or template-upload interface and still reads `.env`.

Protected saving/reading requires Windows. If the protected file becomes corrupt or cannot be decrypted, startup fails explicitly instead of falling back silently. First try the original Windows account/computer. To deliberately reconfigure, stop the app, back up the profile, rename only `config\service-settings.dpapi` out of the way, restart, and re-enter settings. Do not remove the databases, registry or template. Backups/imports on another account or computer may require re-entering credentials.

#### Explicit import of existing data

Close the source application and its scheduler first, and back up its data. Run import **before the first launch** of the destination profile. Import refuses an existing destination, including an empty directory; it does not merge or overwrite profiles.

```powershell
.\.venv\Scripts\python.exe -m src.main import-data `
  --source "C:\Repos\agentic-project-timesheet-assistant" `
  --destination "$env:LOCALAPPDATA\TimesheetAssistant" `
  --source-closed
```

The source must use the standard layout containing `data\timesheet.db`, `data\checkpoints.db`, and `config\projects_registry.json`. Custom source path overrides are not inferred from `.env`. The import validates the registry and snapshots both SQLite databases with SQLite's backup API, including committed WAL data. It preserves approved entries, activity audit and pending reviews. The destination is published only after the complete import succeeds.

Only the project registry, these databases, the optional default templates `data\templates\timesheet_template.xlsx` and `data\templates\timesheet_template_rowwise.xlsx`, and monthly exports (including numbered copies for both layouts) are imported. MCP configuration is reset to bundled defaults; source `.env`, credentials, sign-in caches and unrelated files are excluded. Sign in again and reconfigure service connections separately. Without `--destination`, import uses the process `TIMESHEET_DATA_DIR` or the default Windows per-user location.

For a different destination, set `TIMESHEET_DATA_DIR` to that same path when launching. To return to repository-development storage, remove the override from that shell:

```powershell
Remove-Item Env:\TIMESHEET_DATA_DIR
```

### Windows desktop launcher

After installing the project, start the windowless Windows GUI entry point:

```powershell
.\.venv\Scripts\timesheet-desktop.exe
```

The source equivalent is `.\.venv\Scripts\python.exe -m src.desktop`. Unlike the development dashboard, the desktop launcher always uses a per-user profile: the portable or MSIX-specific default above, or the absolute `TIMESHEET_DATA_DIR` override. It never implicitly imports repository data or reads the repository `.env`.

- The launcher opens the default browser only after the loopback dashboard is ready.
- Starting it again for the same profile verifies the existing server using its private token and opens that dashboard instead of starting another process. Activation details in `run\desktop-session.dpapi` are encrypted for the Windows user; the token is not printed or logged.
- Closing or navigating away from a browser tab does **not** stop the process or its scheduler. Relaunch the desktop application to reopen the dashboard.
- Use **Exit application** in the navigation and confirm. New operations are blocked, the scheduler stops accepting work, and active operations finish before the server exits. Exit never approves pending hours or exports automatically. Unsaved browser edits are discarded.
- Microsoft 365 sign-in can take several minutes to complete or time out; an exit request waits for an active sign-in too. Do not force-kill the process unless accepting the risk of interrupting work.
- The OS releases the profile lock on a crash; the next launch replaces stale activation data. A leftover `run\desktop.lock` file is normal, not proof that the app is running.
- Another program, a different profile, or a manual development dashboard using `127.0.0.1:8765` produces a startup error. The launcher neither reuses nor stops that service. Do not run a separate CLI scheduler or manual dashboard against the same profile.
- Windowless startup errors show a Windows error dialog. Application/server warnings and errors go to rotating `run\desktop.log` files under the profile; access logging is disabled. Protect logs and the rest of the profile with OS permissions.

**Notification-area icon.** While the desktop launcher runs, an icon shows the activity capture state: red with a white dot while recording, amber with a pause sign when paused, blue when off and grey if capture is failing. Click it to open the dashboard; right-click for **Open dashboard**, **Pause recording** or **Resume recording**, and **Exit**. Windows may put new icons behind the **^** arrow; drag it onto the taskbar to keep it visible. A start with Windows that finds capture on also shows a notification.

**Start with Windows** is off until you turn it on. The app then starts at sign-in without opening a browser (`--background`) and resumes capture if you left it on. Microsoft 365 sign-in is not restored and the scheduler is not started, so open the dashboard for those.

- **Installed MSIX:** turn on **Timesheet Assistant Preview** under Windows **Settings > Apps > Startup**. **Activity capture** in the dashboard has a button that opens that page.
- **Standalone ZIP:** tick **Start with Windows** under **Activity capture**. This writes a `TimesheetAssistant` value under `HKCU\Software\Microsoft\Windows\CurrentVersion\Run` pointing at the current folder; untick it before moving or deleting the folder.
- **From source:** not available.

The existing `timesheet-ui` / `python -m src.web.app` command remains a manual development server: it prints a private URL, does not automatically open a browser, and retains repository storage unless explicitly opted into a profile. Its managed server also supports **Exit application**. Refreshing old browser pages is not a substitute for restarting an older server after code changes.

This launcher is not a Windows service. MSIX packaging does not replace clean-machine installation and upgrade testing.

### Standalone Windows build (unsigned)

Build on Windows with x64 Python 3.11 or later. The initial build was verified using Python 3.14.2. After creating the virtual environment:

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[dev,build]"
.\windows\build.ps1
```

The script runs PyInstaller, verifies required runtime/configuration/frontend/time-zone/CA resources and the x64 GUI executable, rejects forbidden user/development files, then writes:

- `dist\TimesheetAssistant\TimesheetAssistant.exe` and its `_internal\` runtime directory.
- `dist\TimesheetAssistant-<version>-win-x64-unsigned.zip`.
- A matching `.zip.sha256` checksum file.

The version comes from `pyproject.toml`. Build tools are pinned, but runtime dependencies use compatible ranges: this is **not** a byte-for-byte reproducible or fully locked release build. Generated build/distribution files are ignored by Git. A failed build must not be distributed; older archives from previous runs may remain.

Extract the **whole ZIP** to a writable location and run `TimesheetAssistant.exe`. Do not copy the executable alone or run it inside the ZIP: it needs the adjacent `_internal` directory. Python does not need to be installed for this bundle. The app opens the browser and uses the per-user profile described above; service configuration and Microsoft 365 entitlement/sign-in are still required. Stop a development dashboard before launching the bundle because both use port 8765.

This is a portable, **unsigned** test distribution, not an installer or production release. Windows may show trust/SmartScreen warnings or block it under organizational policy; follow your administrator's distribution policy rather than bypassing protection. Clean-machine testing, dependency/license review, trusted production signing and upgrades remain to be completed.

The opt-in smoke test launches the actual executable and opens browser tabs. It needs a free port 8765, strips Python from the child process's `PATH`, runs from a foreign working directory and uses only an isolated synthetic profile:

```powershell
# Close the running dashboard first. Prefer testing an extracted copy of the ZIP.
$env:TIMESHEET_FROZEN_EXE = (Resolve-Path .\dist\TimesheetAssistant\TimesheetAssistant.exe).Path
.\.venv\Scripts\python.exe -m pytest tests\test_frozen.py -q
Remove-Item Env:\TIMESHEET_FROZEN_EXE
```

Verified offline: frontend assets, profile seeding without reading a working-directory `.env`, DPAPI settings save/reload without returning keys, template upload/no-overwrite, real LangGraph/SQLite initialization, duplicate-instance reopening, explicit exit and restart persistence. The test never signs in, collects Microsoft 365 activity, calls the model, approves hours, exports or starts scheduled jobs. It does not certify external connectivity from the frozen build or a clean Windows machine. Normal regression runs skip this test unless explicitly enabled.

### GitHub Actions Windows build

The [Windows standalone build workflow](.github/workflows/windows-build.yml) runs on branch pushes, pull requests and manual dispatch. It uses a GitHub-hosted Windows 2025 x64 runner with Python 3.14.2 to:

1. Install the application, development and pinned build tooling, then check dependency compatibility.
2. Run the normal synthetic regression suite, including native Windows lifecycle/DPAPI tests.
3. Run the same `windows\build.ps1` used locally to build and verify the unsigned distribution.
4. Build a separate unsigned Preview MSIX with the Windows SDK, using the workflow run number as its fourth version component.

It does not upload the unsigned builds. No Azure, Microsoft 365 or signing secrets are needed. The workflow token has read-only repository access, checkout credentials are not persisted, and third-party action references are pinned to commit SHAs. Builds use compatible runtime dependency ranges, so the pinned interpreter/actions/build tools do not make releases fully reproducible.

Stopping uploads applies only after this workflow change is merged; existing Actions artifacts and downloaded copies are not removed. The browser-opening frozen smoke test remains opt-in/local and is skipped in CI. A successful CI run verifies the build, SDK package validation and unit/native regression tests, **not** interactive MSIX behavior or installation on a clean Windows machine. This workflow does not sign, publish a GitHub Release, deploy to Azure or install anything for users.

### Encrypted Windows draft releases

The [release workflow](.github/workflows/windows-release.yml) is prepared for Microsoft Artifact Signing, but requires the setup below and a successful live run before it can be relied on. A push of a `vMAJOR.MINOR.PATCH.REVISION` tag pointing to a commit on `main` runs tests, builds and signs a separate-identity MSIX, checks its signature and timestamp, then creates a **draft prerelease** containing only an AES-256 ZIP and its SHA-256 checksum. The ZIP contains the signed MSIX and its checksum; it does not contain the portable build. No GitHub Packages package is published.

Before creating a release tag:

1. Configure and protect a GitHub environment named `release`, including required reviewers and deployment branch/tag restrictions supported by your GitHub plan. GitHub can otherwise create an unprotected environment automatically. Restrict who can create or move release tags and change workflows, environment settings and secrets.
2. Set up [Microsoft Artifact Signing](https://learn.microsoft.com/en-us/azure/artifact-signing/overview), including an eligible validated identity, signing account and certificate profile. Confirm regional availability, eligibility and pricing. Grant the GitHub identity the **Artifact Signing Certificate Profile Signer** role at the appropriate scope.
3. Configure an Entra application or managed identity with a GitHub OIDC federated credential: issuer `https://token.actions.githubusercontent.com`, audience `api://AzureADTokenExchange`, and subject `repo:GiddyGiddy/agentic-project-timesheet-assistance:environment:release`. The workflow uses Azure CLI authentication through `azure/login`; no Azure client secret is needed.
4. Add these environment variables to `release`: `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID`, `ARTIFACT_SIGNING_ENDPOINT`, `ARTIFACT_SIGNING_ACCOUNT`, `ARTIFACT_SIGNING_PROFILE`, and `MSIX_PUBLISHER`. Set `MSIX_PUBLISHER` to the exact certificate subject of the signing profile; MSIX publisher and signing certificate must match.
5. Add environment secret `RELEASE_ARCHIVE_PASSWORD`: a strong, randomly generated password of at least 16 characters, without line breaks. Share it through a separate secure channel, not release notes, chat or the repository. Recipients need an AES-compatible ZIP tool such as 7-Zip; standard Windows ZIP extraction may not support AES.

The first three tag components must exactly match `project.version` in `pyproject.toml`; all four components must be in `0..65535`. Choose a strictly higher version than existing releases of the **same identity**; the workflow does not enforce version monotonicity. After reviewing and merging the workflow, tag an approved commit on `main` and push the tag. Approve the protected environment when prompted. Inspect the Actions run and draft assets, verify the checksum, and test installation and upgrade before manually publishing the draft. A failed upload can leave an incomplete draft; inspect and remove or repair it before retrying, because a rerun cannot create a second release for the same tag.

This package has identity `GiddyGiddy.TimesheetAssistant` and is a separate installation from the self-signed Preview. It is not an in-place Preview upgrade: back up and explicitly import data into its new profile, then re-enter credentials. Clean-machine installation, actual data migration and live cloud signing still require validation. Verify the signed package under your organization's trust policy.

Encryption restricts access to the archive contents only: this public repository's source, older public CI artifacts, previously downloaded files and files redistributed by password holders remain accessible. ZIP entry names may be visible without the password. Rotate a compromised password and redistribute a newly encrypted archive; existing copies cannot be recalled.

### Preview MSIX: direct download and local pilot signing

The Preview package is intentionally separate from a future Store/production package:

| Setting | Preview value |
|---|---|
| Display name | Timesheet Assistant Preview |
| Identity | `GiddyGiddy.TimesheetAssistant.Preview` |
| Publisher | `CN=TimesheetAssistantPreview` |
| Architecture | x64 |
| Declared OS minimum | Windows 10 build 19041; use a supported Windows version |
| Storage | `%LOCALAPPDATA%\Packages\<package-family>\LocalState\TimesheetAssistant` |

It is a full-trust desktop application with a Start menu entry and original generated clock icons, not an AppContainer or background Windows service. The minimum OS declaration is not clean-machine certification. It still uses port 8765, so close the development/portable dashboard before starting it.

Build locally after the standalone bundle, with the Windows 10/11 SDK installed:

```powershell
.\windows\build-msix.ps1 -Revision 1
```

The SDK validates the manifest, resources and package while creating `dist\TimesheetAssistantPreview-0.1.0.1-x64-unsigned.msix` and its `.sha256` file. Version is `<project-major>.<minor>.<patch>.<revision>`; every component must fit 0..65535. Local revision defaults to zero; CI uses its workflow run number and fails explicitly if it no longer fits. Use a strictly higher version for updates and preserve the package identity/publisher.

Unsigned MSIX artifacts are build inputs, **not normally installable** downloads. For a pilot, a maintainer creates a certificate **once** in their own Personal certificate store and retains it for subsequent updates:

```powershell
$cert = New-SelfSignedCertificate -Type Custom -Subject "CN=TimesheetAssistantPreview" `
  -FriendlyName "Timesheet Assistant Preview pilot signing" `
  -KeyUsage DigitalSignature -KeyAlgorithm RSA -KeyLength 2048 -HashAlgorithm SHA256 `
  -KeyExportPolicy NonExportable -CertStoreLocation "Cert:\CurrentUser\My" `
  -TextExtension @("2.5.29.37={text}1.3.6.1.5.5.7.3.3", "2.5.29.19={text}") `
  -NotAfter (Get-Date).AddYears(1)
.\windows\sign-preview.ps1 `
  -Package ".\dist\TimesheetAssistantPreview-0.1.0.1-x64-unsigned.msix" `
  -CertificateThumbprint $cert.Thumbprint
```

Signing creates a separate `-pilot-signed.msix`, its SHA256 file and a **public-only** `.msix.cer`. It refuses an existing signed output, checks the Preview identity, certificate subject/validity/code-signing usage, and uses the private key directly from `CurrentUser\My`. It never exports the private key, changes trusted stores or installs the application. This self-signed, untimestamped certificate is only for a controlled pilot; keep its private key secure and plan renewal before expiry.

For a controlled pilot, distribute the signed MSIX and checksum in an encrypted release archive and provide the public certificate separately. Pin the release tag to the exact build commit and identify the certificate thumbprint in the notes. The automated trusted-release workflow above is separate from this self-signed pilot process.

Before installing, recipients must verify the checksum and independently confirm the public certificate's thumbprint with the publisher. An administrator must explicitly approve trusting that **public certificate** in `LocalMachine\TrustedPeople` according to organizational policy; do not install a private PFX or add it as a trusted root. Neither build nor signing scripts do this. After trust approval, Windows can verify the signature and the user can install the MSIX through App Installer or `Add-AppxPackage`. Never disable signature validation to install it.

Launch **Timesheet Assistant Preview** from Start. It begins with a fresh profile and no Microsoft 365 token. Back up the profile before uninstalling: Windows can remove MSIX `LocalState` data. To import existing data, install but do not launch Preview, obtain its family using `Get-AppxPackage -Name GiddyGiddy.TimesheetAssistant.Preview`, and pass the new full `LocalState\TimesheetAssistant` path to the existing offline `import-data --destination` command. The source must be closed and the destination must not exist; nothing imports credentials automatically.

The Preview was installed and launched on one machine, then upgraded from 0.1.0.2 to 0.1.0.3 with registry and MCP configuration preserved, and later from 0.1.0.5 to 0.1.0.7 with saved settings and databases preserved. Window capture was checked in the installed package. Clean-machine installation, actual timesheet preservation and uninstall behavior remain unverified. A future Store identity must come from Partner Center. Switching from this Preview publisher/identity to the trusted release is a separate installation and explicit data migration, not an in-place update.

## Setup

Use Python 3.11 or later. From the project root in PowerShell:

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
Copy-Item .env.example .env
```

### Azure OpenAI

Create a deployment in an Azure OpenAI or Foundry resource and put its endpoint, deployment name and API key in development `.env` or the Windows profile setup form. Choose a model that supports function calling. Check the model's lifecycle status before relying on it; `gpt-4.1-mini` is currently marked as legacy.

### Microsoft 365 source

`M365_SOURCE`, or **Microsoft 365 data** in the profile setup form, selects where activity comes from:

| Value | Reads through | Needs |
|---|---|---|
| `workiq` (default) | Work IQ MCP server | Microsoft 365 Copilot licence and Work IQ usage billing |
| `graph` | Microsoft Graph directly, read-only | A mailbox and Teams in a work or school account; no Copilot licence |
| `none` | Nothing | Git and captured activity only; meetings cannot be removed from measured time |

The choice is explicit: there is no automatic fallback after an error. It applies to email, calendar and chat collection without editing `mcp_servers.json`. The optional Teams review message works with `workiq` only.

### Microsoft 365 (direct Graph, no Copilot licence)

A tenant administrator must register the app as in step 3 of the Work IQ setup below, add the delegated Microsoft Graph permissions `Mail.Read`, `Calendars.Read` and `Chat.Read`, and grant admin consent. Under Microsoft's default consent policy users cannot consent to these themselves. Then set `M365_SOURCE=graph`, `TENANT_ID` and `CLIENT_ID`, and check access:

```powershell
.\.venv\Scripts\python.exe -m src.main m365-check
```

The check reads one message ID, calendar ID and chat, so a missing permission shows at once. The records and field limits match Work IQ collection. Graph pages results fully, so busy days need no time-window splitting. Throttled requests are retried up to three times. The token is sent only to `graph.microsoft.com`. Teams channel messages are still not collected. Microsoft does not meter these calls; Azure OpenAI is still billed.

### Microsoft 365 (Work IQ)

A tenant administrator must set up the following in the tenant that holds the mailbox:

1. Enable Work IQ for the tenant (the Work IQ service principal exists) and configure usage-based billing, including a spending policy that covers the **Work IQ API** and includes the user.
2. Assign a Microsoft 365 Copilot licence to the user.
3. Register a single-tenant app. Enable public client flows and add `http://localhost` as a **Mobile and desktop** redirect URI. Do not create a client secret.
4. Add the delegated Work IQ permissions `WorkIQ.Read`, `WorkIQ.Act` and `WorkIQAgent.Ask`, and grant admin consent. The MCP endpoint returns 403 without `WorkIQAgent.Ask`.
5. Review the Work IQ MCP tenant policy. Writes are blocked by default, which is why Teams sending is disabled.

Then set `TENANT_ID` and `CLIENT_ID` in `.env` and check the connection. This signs in through the browser and lists tools; it reads no mail or chat data:

```powershell
.\.venv\Scripts\python.exe -m src.main m365-check
```

The dashboard has the same check under **Setup & integrations > Sign in to Microsoft 365**. Tokens live only in the current process. The dashboard scheduler uses the dashboard's session; for a CLI run, retry or scheduler pass `--sign-in` to sign in within that process. A scheduler cannot sign in unattended after a restart.

On Windows, Work IQ's MCP HTTPS connection uses the system certificate trust store, including certificates installed by your organization's administrators. Certificate-chain and hostname verification remain enabled; other MCP connections and non-Windows defaults are unchanged. If a required certificate is missing or expired, ask your administrator to correct the trust configuration rather than disabling TLS verification.

Tool discovery confirms connectivity, not permission to read every resource. Work IQ read failures include structured HTTP status/error codes when available, without logging source content. Teams collection includes messages at the day's start and excludes the next day's start. Failed collection remains resumable with `retry` and never generates a partial proposal.

### Projects

Edit `config\projects_registry.json` (or use the dashboard) and replace the example project with real project codes, clients, email domains, Teams channel names and keywords. Codes must be unique and match the project codes in a column-wise Excel template. `project_name` is optional extra context for the mapper and review message; the row-wise export also displays it.

### Excel template

Choose the layout under **Setup & integrations > Excel layout** and save it before uploading a template. Existing configurations default to days in columns. Both layouts generate a basic template on the first export with approved entries if their template is missing; a generated workbook is not a corporate template. Regenerating a month creates a numbered copy (for example `timesheet-2026-11-rowwise-2.xlsx`); **Download Excel** retrieves the latest copy for the selected layout. Earlier copies remain in the output folder. Existing templates and exports are never overwritten.

#### Days in columns

Place an existing corporate `.xlsx` at `data\templates\timesheet_template.xlsx` or set `TEMPLATE_PATH`, then configure `excel` to match it:

- `sheet_name`: exact worksheet name.
- `header_row`: one-based row that contains each day number, unless explicit `day_columns` are given.
- `project_column`: one-based column that contains project codes.
- `first_project_row` and optional `last_project_row`: rows to inspect for project codes.
- Optional `month_header_cell`, `month_header_format`, `monthly_total_column` and `write_total_formula`.

By default each day of the exported month needs a unique header with its day number (integer, numeric text, or a date in that month). For a template without suitable headers, map days to columns explicitly:

```json
{
  "sheet_name": "Timesheet",
  "project_column": 1,
  "first_project_row": 6,
  "last_project_row": 30,
  "month_header_cell": "B2",
  "month_header_format": "%B %Y",
  "day_columns": {"1": "C", "2": "D", "3": "E", "...": "...", "31": "AG"},
  "monthly_total_column": "AH",
  "write_total_formula": false
}
```

Every day of the month must map to a distinct column, and the header, project, day and total locations must not overlap. If `write_total_formula` is true, a SUM formula is added to **blank** cells in the total column only; existing formulas are preserved and other values are never replaced. Each project with approved entries must appear exactly once, and its day cells must be ordinary writable cells (no formulas or merged cells). Registered project rows are cleared across the recognised day columns and then filled with approved hours; other rows are untouched.

For a generated template, registered project codes are placed in sorted order starting at `first_project_row`. With a header row and no explicit mapping, days 1–31 use the first available columns, skipping the project, total and month-header cells. With explicit mapping, day headers are written on `header_row`, or immediately above the first project row when possible; if projects begin on row 1 and no header row is configured, there are no column headings. A configured `last_project_row` must fit every project. Explicit mappings must include every day of the exported month. The template is created once and is not updated when projects or layout change; update it manually or select a new template path.

#### Days in rows

Select **Days in rows** and enter an Excel date format, such as `dd.mm.yyyy` or `dd/mm/yyyy`. Each registered project gets a worksheet with its optional project name and project code in rows 1 and 2, the month heading in row 3, and weekday, date, and approved hours in columns A, B and C beginning at row 5. All calendar days appear; hours are blank when none were approved. The weekday defaults to English; change its locale using Excel's Format Cells dialog. Weekday and date cells contain separate Excel dates, so edit both if changing a date. When enabled, the total formula is placed in C37. Changes apply to new exports, not previously generated files.

The row-wise template is separate: by default `data\templates\timesheet_template_rowwise.xlsx`, or the configured `TEMPLATE_PATH` with `_rowwise` appended to its stem. An uploaded row-wise template must have the configured sheet name, labels `Project` in A1, `Project number` in A2, `Weekday` in A4, `Date` in B4 and `Hours` in C4, and writable cells B1, B2, A3 and A5:C35. Formula and merged input cells are rejected; an existing total formula in C37 is preserved. An older two-column template is adapted in the output only if C4, C5:C35, B37 and C37 are empty; otherwise update the template manually, including moving or updating its total formula. The original template is never changed. The output is `timesheet-YYYY-MM-rowwise.xlsx`, separate from the column-wise export. Uploads and downloads use the saved layout. A missing project name leaves its header value blank.

The output is a new `.xlsx` and is never written over an existing file or the template. `openpyxl` does not calculate formulas, so open the result in Excel to recalculate. It may not preserve every advanced Excel feature; validate against a copy of your template first. Macro-enabled templates are not supported.

### Other MCP servers

The MCP client can also call any MCP server's tools directly. Define the server in `servers` and the operations in `operations` with the real tool names and arguments. The placeholders `{date}`, `{start_datetime}`, `{end_datetime}` and `{timezone}` are filled in, and `${NAME}` references read from the environment. The three read operations must return JSON records (an array of objects, or MCP text blocks holding JSON), and `send_review` must deliver `{message}` and report errors through MCP. Set `"disabled": true` on an operation to turn it off. Changing the configuration requires restarting a running scheduler.



## Known gaps and follow-up work

- **Production validation:** live Microsoft 365 collection and proposal generation have been verified with sample activity. High-volume histories, other tenant policies and representative production project mappings still need validation before relying on the application.
- **Teams:** channel messages are not collected, only one-to-one and group chats. The review message to Teams is disabled and Teams replies are not processed.
- **Unused write permission:** the sign-in requests `WorkIQ.Act` although the app only reads data. Remove it from the app registration and the requested scopes if you never enable Teams sending.
- **Unattended runs:** tokens are not persisted, so a restarted scheduler needs a person to sign in again.
- **Model lifecycle:** `gpt-4.1-mini` is marked as legacy by Azure and may need replacing.
- **Single user:** DPAPI protects saved profile settings, not access by other programs using the same account. There is no multi-user authentication or application-level user isolation; never share or publicly expose the dashboard.
- **Local storage:** SQLite files, workbooks and development `.env` are not encrypted by the application.
[![M8ven Score](https://m8ven.ai/badge/mcp/giddygiddy/agentic-project-timesheet-assistance)](https://m8ven.ai/mcp/giddygiddy/agentic-project-timesheet-assistance?s=readme)
