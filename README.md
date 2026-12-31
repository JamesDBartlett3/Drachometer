# Drachometer

<img src="drachometer-logo.svg" alt="Drachometer logo" width="38" height="38" />

Drachometer: "drachma" (ancient Greek currency) + "meter" = a token usage meter for Claude Code.

A Claude Code hook that logs every turn and tool call to a local SQLite database, with a browser dashboard for exploring token usage, costs, and cache efficiency. Features model-aware pricing, multi-sort tables, date filtering, live SSE refresh, and rich charts. No API keys or external services.

![Dashboard](https://img.shields.io/badge/dashboard-localhost:9873-c87533)

<img alt="Dashboard screenshot" src="screenshots/drachometer-screenshot.png" />

## One-Line Install (Windows PowerShell)

```powershell
irm https://raw.githubusercontent.com/JamesDBartlett3/drachometer/main/drachometer-install.ps1 | iex
```

## One-Line Install (Mac, Linux, and WSL2)

```bash
curl -fsSL https://raw.githubusercontent.com/JamesDBartlett3/drachometer/main/drachometer-install.sh | bash
```

These bootstrap scripts resolve the latest published release via the GitHub Releases API, download the single packaged zip artifact to a temporary directory, extract it, and then run the existing installer. The installer finds your Python interpreter, copies hook scripts to `~/.claude/hooks/drachometer/`, registers them in `~/.claude/settings.json`, creates the database, and runs a smoke test.

## Customizing the Install

The bootstrap scripts accept environment variables so you can point them at a fork, a private mirror, or a locally built zip:

| Variable                   | Default                                               | Purpose                                                             |
| -------------------------- | ----------------------------------------------------- | ------------------------------------------------------------------- |
| `DRACHOMETER_REPO`         | `JamesDBartlett3/drachometer`                         | GitHub `owner/repo` used to resolve releases                        |
| `DRACHOMETER_RELEASES_API` | `https://api.github.com/repos/<REPO>/releases/latest` | Full URL for the GitHub Releases API call                           |
| `DRACHOMETER_ASSET_NAME`   | `drachometer.zip`                                     | Filename of the release asset to download                           |
| `DRACHOMETER_ARCHIVE_URL`  | _(not set)_                                           | When set, skips the API lookup and downloads from this URL directly |

Both scripts also accept `file://` paths and plain local filesystem paths for `ARCHIVE_URL`, which lets you install completely offline from a locally built zip:

```powershell
# Windows — install from a local zip
$env:DRACHOMETER_ARCHIVE_URL = "file://C:/path/to/drachometer.zip"
irm https://raw.githubusercontent.com/JamesDBartlett3/drachometer/main/drachometer-install.ps1 | iex
```

```bash
# Mac/Linux/WSL2 — install from a local zip
DRACHOMETER_ARCHIVE_URL="file:///path/to/drachometer.zip" \
  curl -fsSL https://raw.githubusercontent.com/JamesDBartlett3/drachometer/main/drachometer-install.sh | bash
```

## Quick Start (Windows zip)

1. Extract the zip
2. Double-click **drachometer-install.bat**
3. Open **[http://localhost:9873/drachometer-dashboard.html](http://localhost:9873/drachometer-dashboard.html)**

That's it. Usage is logged automatically from that point on.

> The installer finds your Python interpreter, copies hook scripts to `~/.claude/hooks/drachometer/`, registers them in `~/.claude/settings.json`, creates the database, and runs a smoke test. Any existing hooks are left in place.

## Dashboard Features

### KPIs

- **Total Cost** with daily average
- **Total Input Context** with cache hit percentage
- **Output Tokens** with uncached input count
- **Turns** with tool call count
- **Sessions** with average turns per session
- **Avg Cost / Session** with per-turn average

### Charts

- **Daily Cost Breakdown** — waterfall chart showing cost by category (uncached input, output, cache read, cache create) with a running total
- **Cost by Day** — line chart with one line per model tier (Opus, Sonnet, Haiku)
- **Top Tools** — horizontal bar chart of most-used tools
- **Cache Hit Rate** — line chart of daily prompt cache efficiency

### Tables

Displayed in a tabbed interface (Repositories / Folders / Sessions / Recent Turns); the active tab persists across reloads.

- **Repositories** — token usage and cost rolled up to the repository level; expand a repo to see the same stats per git branch. Turns are grouped by repository root (resolved via git), so work done in a repo's subdirectories rolls up into that repo instead of appearing as separate entries. Directories outside any git repository are not listed; folders this machine cannot check (deleted, or recorded on another mesh machine) are listed by path. Optionally, Preferences can group repositories by owner (taken from each repo's origin remote): every owner gets a row with its totals and its repositories below it, and clones of the same repository in different locations merge into one row
- **Folders** — the directory hierarchy as a tree with usage rolled up at every level, fully expanded until you collapse a folder. Each tree starts at the lowest folder that contains everything in it; the folders above that one are listed in small print over its name. Click the name of a repository to see its branches in the Repositories view
- **Sessions** — cost, tokens, model, directory, and branch per session, plus the machine it ran on when the database holds more than one
- **Recent Turns** — last 50 turns with full token breakdown

Sessions and Recent Turns list individual turns, so turns removed by [data retention](#data-retention) are missing there. A note under the table says how many; every total still includes them.

### Interactive Features

- **Date range slicer** — preset buttons (All, Today, 7d, 30d, 90d) and a Flatpickr date range picker in the header; selection persists across refreshes
- **Machine picker** — with more than one machine in the database (see [Mesh Replication](#mesh-replication-lanvm)), a list in the header switches the whole dashboard between all machines, this machine, and any other single machine; the choice persists across reloads
- **Hourly drill-down** — when a single date is selected, time-based charts automatically switch from daily to hourly granularity
- **Multi-sort tables** — click any column header to sort; Ctrl+click to add secondary/tertiary sort columns (▲/▼ indicators with subscript priority)
- **Rich chart tooltips** — hover over any chart element to see cost and full token breakdown (uncached input, output, cache read, cache create)
- **Live refresh** — the dashboard auto-updates via SSE when the database changes (no manual reload needed); re-renders are debounced to at most one per 5-second window so active sessions don't make the visuals twitch, and the charts only animate what changed
- **Settings modal** — the hamburger menu opens a two-tab settings modal (Preferences with theme, usage-history retention, and repository grouping; Mesh Network for all mesh configuration); the "peers connected" pill opens the same modal on the Mesh tab
- **Theme** — dark/light mode toggle in Preferences, plus a field to paste a [tweakcn](https://tweakcn.com/themes/community) theme link (or slug) for any community theme. A theme recolors the app around its primary color and overrides the Dark/Light toggle; the date range calendar follows the theme's own colors, corner radius and shadow, as on tweakcn; chart colors are assigned in each visual's axis order (most-used tool, alphabetical model tiers, the waterfall's category order) starting with the primary, with the remaining datapoints colored by color-theory harmonies of it
- **Mesh share string** — one-click copy of `<mesh-id> <lan-ip>:<port>`, which a peer can paste into their single "Join by mesh id" box (with only the id, their machine looks for yours on its local subnets)
- **Listen interface selector** — choose which network interface/subnet the mesh listener binds to (all interfaces, loopback, or a detected NIC); changing it restarts the listener and keeps the advertised address (what peers and the share string use) consistent with the new interface. A banner says so when nothing can reach the listener, for example because the chosen address is gone
- **Release update notice** — the dashboard checks GitHub Releases and shows a banner when a newer semver release is available
- **Info tooltips** — hover over any card's info icon for an explanation of how to read that visual
- **Local timezone** — all dates and times display in your browser's timezone
- **Model-aware pricing** — costs are calculated per-row using each turn's actual model (Opus, Sonnet, or Haiku pricing)

## What Gets Logged

Each **turn** (one assistant response) records:

- Token counts: uncached input, output, cache read, cache creation
- Model relationship (`model_id`) to the `models` dimension table
- Working directory and git branch
- Stop reason
- Timestamp (UTC)

Each **tool call** records:

- Tool name and input
- Exit code and errors
- Linked back to the parent turn

All data is extracted from Claude Code's transcript files — no API keys or external services required.

Each **model** row in the dimension table stores:

- Model key from transcript data (e.g. `claude-opus-4-20250115`)
- Model name
- Model version
- Model provider
- Token pricing (input, output, cache read, cache creation)

## How It Works

The installer registers two Claude Code hooks:

- **Stop** — fires after each assistant turn. Reads the session's transcript to extract token usage, model, and stop reason. Upserts model metadata into the `models` table, then writes the turn row with the ID of this machine and how often each tool was used, and updates the hourly totals.
- **PostToolUse** — fires after each tool call. Writes a row to the `tool_calls` table. The next Stop in that session attaches it to its turn.

### What counts as usage

Every API call in a session's transcripts counts exactly once, toward the first Stop at or after it. That includes:

- all calls of a turn, not just the last one;
- **subagents**, which have transcripts of their own;
- calls by other models, for example a Sonnet subagent of an Opus session. Each model's share of a turn is stored and priced separately, so such a turn has one line per model under Recent Turns but still counts as one turn;
- turns you interrupted. Their usage counts toward the next turn in the session. If none follows within an hour, they are recorded as a turn of their own. A turn that is only waiting on you, at a permission prompt for example, looks the same; once it resumes, it is still one turn.

History that a forked session copied from the original is not counted again.

A turn's final message is often written just after the Stop hook starts, so the hook waits up to one second for it. Every five minutes, the dashboard server also rereads the transcripts that changed and adds whatever is still missing.

**Updating from 0.0.5 or earlier:** those versions recorded only the last API call of each turn, and often nothing at all, so their numbers were far too low. When the new dashboard server first starts, it corrects every recorded turn whose transcript still exists in `~/.claude/projects`. Expect your totals to go up sharply. Turns whose transcript is gone keep their old numbers; Claude Code deletes old transcripts after a while (see its `cleanupPeriodDays` setting).

On first run, the hook also starts a lightweight HTTP server (port 9873) that serves the dashboard and reads directly from the live database.
The installer now detects the installed version and runs migrations automatically before files are copied.
When the installer finds models with missing metadata during migration, it prompts for any missing name/version/provider/pricing values.

## Automatic Migration Mechanism

During install/upgrade, `drachometer-install.py`:

1. Reads the installed app version from `~/.claude/hooks/drachometer/drachometer-version.json` (defaults to `0.0.0` when not present).
2. Applies migration steps for older versions while preserving existing data.
   - Database filename/path migration for known legacy locations.
   - Hook settings migration for HTTP server behavior changes (removes legacy direct `drachometer-serve-dashboard.py` hooks).
   - Database schema migration/backfill via normal DB initialization.
3. Copies the latest files and writes the new version metadata.

The SQL migration files are still available for manual use when needed, applied in order and tracked in a `schema_migrations` table so each runs at most once:

- `migrations/001_migrate_to_model_dimension.sql`
- `migrations/002_add_mesh_oplog.sql` — adds the mesh replication `oplog` table and a global `uid` for `tool_calls` (see [Mesh Replication](#mesh-replication-lanvm))

`001` performs the model-dimension migration in one transaction by:

1. Creates `models` if it does not exist.
2. Adds `turns.model_id` as a foreign key to `models(id)`.
3. Inserts one `models` row per distinct non-empty legacy `turns.model` value.
4. Backfills `turns.model_id` by joining legacy `turns.model` values to `models.model_key`.
5. Creates `idx_turns_model_id` for query performance.

### Full schema diagrams

Before migration (legacy schema):

```text
turns
├─ id                    INTEGER PRIMARY KEY AUTOINCREMENT
├─ session_id            TEXT NOT NULL
├─ turn_id               TEXT NOT NULL
├─ recorded_at           TEXT NOT NULL
├─ stop_reason           TEXT
├─ input_tokens          INTEGER NOT NULL DEFAULT 0
├─ output_tokens         INTEGER NOT NULL DEFAULT 0
├─ cache_read_tokens     INTEGER NOT NULL DEFAULT 0
├─ cache_creation_tokens INTEGER NOT NULL DEFAULT 0
├─ cwd                   TEXT
├─ git_branch            TEXT
└─ model                 TEXT
   UNIQUE(session_id, turn_id)

tool_calls
├─ id          INTEGER PRIMARY KEY AUTOINCREMENT
├─ turn_pk     INTEGER REFERENCES turns(id) ON DELETE CASCADE
├─ session_id  TEXT NOT NULL
├─ turn_id     TEXT NOT NULL
├─ recorded_at TEXT NOT NULL
├─ tool_name   TEXT
├─ tool_input  TEXT
├─ exit_code   INTEGER
└─ error       TEXT
```

After migration (new schema):

```text
models
├─ id                            INTEGER PRIMARY KEY AUTOINCREMENT
├─ model_key                     TEXT NOT NULL UNIQUE
├─ model_name                    TEXT
├─ model_version                 TEXT
├─ model_provider                TEXT
├─ input_price_per_mtok          REAL
├─ output_price_per_mtok         REAL
├─ cache_read_price_per_mtok     REAL
└─ cache_creation_price_per_mtok REAL

turns
├─ id                    INTEGER PRIMARY KEY AUTOINCREMENT
├─ session_id            TEXT NOT NULL
├─ turn_id               TEXT NOT NULL
├─ recorded_at           TEXT NOT NULL
├─ stop_reason           TEXT
├─ input_tokens          INTEGER NOT NULL DEFAULT 0
├─ output_tokens         INTEGER NOT NULL DEFAULT 0
├─ cache_read_tokens     INTEGER NOT NULL DEFAULT 0
├─ cache_creation_tokens INTEGER NOT NULL DEFAULT 0
├─ cwd                   TEXT
├─ git_branch            TEXT
├─ model                 TEXT
├─ model_id              INTEGER REFERENCES models(id)
├─ machine_id            TEXT      -- the machine the turn ran on
├─ tool_counts           TEXT      -- JSON, e.g. {"Bash": 3, "Read": 1}
└─ session_start         INTEGER   -- 1 on the first turn of its session
   UNIQUE(session_id, turn_id)

tool_calls
├─ id          INTEGER PRIMARY KEY AUTOINCREMENT
├─ turn_pk     INTEGER REFERENCES turns(id) ON DELETE CASCADE
├─ session_id  TEXT NOT NULL
├─ turn_id     TEXT NOT NULL
├─ recorded_at TEXT NOT NULL
├─ tool_name   TEXT
├─ tool_input  TEXT
├─ exit_code   INTEGER
└─ error       TEXT

usage_hourly                       -- totals per hour; kept when turns are purged
├─ machine_id            TEXT
├─ hour                  TEXT      -- UTC, e.g. 2026-12-24T21
├─ model_key             TEXT
├─ cwd                   TEXT
├─ git_branch            TEXT
├─ turns, session_starts, input_tokens, output_tokens,
│  cache_read_tokens, cache_creation_tokens   INTEGER
├─ tool_counts           TEXT
└─ rev                   INTEGER   -- grows with every change; peers fetch what is newer
   PRIMARY KEY(machine_id, hour, model_key, cwd, git_branch)

machines
├─ machine_id TEXT PRIMARY KEY
├─ name       TEXT NOT NULL
└─ updated_at TEXT NOT NULL

schema_migrations
└─ version TEXT PRIMARY KEY

Relationships
├─ tool_calls.turn_pk -> turns.id
└─ turns.model_id -> models.id
```

The machine columns, `usage_hourly`, and `machines` need no SQL script. The installer, the hook, and the dashboard server all add them on first use and fill them in from the existing rows.

Recommended manual upgrade procedure (if you run SQL migration directly):

1. Stop Claude Code so no writes occur during migration.
2. Back up the database:
   - `cp ~/.claude/drachometer.db ~/.claude/drachometer.db.bak`
3. Run the migration scripts, in order:
   - `sqlite3 ~/.claude/drachometer.db < migrations/001_migrate_to_model_dimension.sql`
   - `sqlite3 ~/.claude/drachometer.db < migrations/002_add_mesh_oplog.sql`
4. Verify migration results:
   - `SELECT COUNT(*) FROM turns WHERE model IS NOT NULL AND TRIM(model) <> '' AND model_id IS NULL;` (should be `0`)
   - `SELECT COUNT(*) FROM turns t LEFT JOIN models m ON m.id = t.model_id WHERE t.model_id IS NOT NULL AND m.id IS NULL;` (should be `0`)
5. Start Claude Code again.

## Model Pricing

All per-token pricing lives in one place — [`drachometer-pricing.json`](drachometer-pricing.json) — and is expressed in dollars per million tokens per model tier:

```json
{
  "tiers": {
    "fable": {
      "model": "claude-fable-5",
      "input": 10.0,
      "output": 50.0,
      "cache_read": 1.0,
      "cache_create": 12.5
    },
    "opus": {
      "model": "claude-opus-5",
      "input": 5.0,
      "output": 25.0,
      "cache_read": 0.5,
      "cache_create": 6.25
    },
    "sonnet": {
      "model": "claude-sonnet-5",
      "input": 2.0,
      "output": 10.0,
      "cache_read": 0.2,
      "cache_create": 2.5
    },
    "haiku": {
      "model": "claude-haiku-4-5-20251001",
      "input": 1.0,
      "output": 5.0,
      "cache_read": 0.1,
      "cache_create": 1.25
    }
  }
}
```

> Pricing is scraped and committed weekly (see below), so the numbers above may already be stale — [`drachometer-pricing.json`](drachometer-pricing.json) is always the source of truth.

The tier is inferred from the model key (e.g. `claude-sonnet-4-6` → Sonnet). The same file is read by all three components, so they never disagree:

- The **dashboard** fetches the latest `drachometer-pricing.json` from the repo (GitHub raw) on load, falling back to the installed copy, then to a built-in table if offline.
- The **hook** reads its installed copy when it first records a model, storing that model's prices in the `models` table.
- The **installer** reads it when creating model rows during install/migration.

A turn's cost uses the model's stored per-row pricing when present (so you can hand-edit a model's prices in the `models` table), otherwise its tier's pricing. A model key that matches no known tier is costed at `$0.00` (an honest "unknown") rather than being silently assumed to be a particular tier.

### Automatic pricing updates

Anthropic does not publish a pricing REST API, so [`.github/workflows/update-pricing.yml`](.github/workflows/update-pricing.yml) runs [`scripts/drachometer-update-pricing.py`](scripts/drachometer-update-pricing.py) on a weekly schedule (and on demand) to scrape the published pricing and commit any changes to `drachometer-pricing.json`.

Every tier is **optional**: if a model disappears from the pricing page (e.g. a withdrawn model), its last-known price is preserved rather than wiped. The scraper is also **fail-loud**: if it can't parse _any_ pricing at all — which means the page format or URL changed — it exits non-zero and writes nothing, so the workflow run fails (notifying maintainers) while the last-good `drachometer-pricing.json` stays in effect.

The `fable` tier is fully wired through the dashboard, hook, and installer, so when Claude Fable pricing is published it is picked up automatically with no code or schema change.

> The autonomous commit needs the repository's Actions token to allow writes — enable **Settings → Actions → General → Workflow permissions → "Read and write permissions"**.

## Data Retention

You can automatically purge old records by setting a retention window (in days):

- Add `"token_usage_retention_days": 30` to `~/.claude/settings.json`, or
- Set `TOKEN_USAGE_RETENTION_DAYS=30` in the environment where Claude Code runs.

When configured, the hook deletes `turns` and `tool_calls` rows older than the retention window each time it runs. Before it does, it saves **hourly totals** per machine, model, directory, and branch: turns, sessions started, tokens, and tool counts. Those are never deleted, so the dashboard's totals and charts, including "All", stay the same after a purge. What a purge removes is the detail: individual turns, sessions, and tool inputs. The dashboard reads each hour either from its turns or from its total, never from both.

- **Sessions** are counted by when they started if the selected range includes purged hours. A session you resume after all its turns were purged counts again.
- Usage purged by version 0.0.5 or earlier is gone; those versions saved no totals.
- Totals are kept by UTC hour. In a time zone offset by 30 or 45 minutes, purged usage near midnight can show on the neighbouring day.

Each machine applies its own retention window. In a mesh the totals are shared, so machines with different windows still show the same numbers. The environment variable takes precedence over `settings.json`. Leave the setting empty (or set it to `0`) to keep everything — a retention value of `0` is treated as disabled, never as a zero-day window (which would delete all existing records), matching the mesh oplog retention's `0 = disabled` convention.

## Mesh Replication (LAN/VM)

> **Status:** Configured from the dashboard. Off by default — single-node users are unaffected.

Mesh replication lets several machines on the same trusted network share one combined view of your Claude Code usage. Each node keeps its own local database and they converge toward the union of everyone's history. The dashboard's machine picker shows all machines together or any one of them.

**All machines in a mesh must run the same Drachometer version.** See [Updating a mesh](#updating-a-mesh).

Mesh is now set up **from the dashboard**, not during installation. Open the dashboard and use the **hamburger menu (☰) to the left of the logo → “Configure Local Mesh Network.”**

### Scope and safety

- **LAN/VM networks only.** This is designed for a home/lab network or a set of VMs. It is **out of scope** for the public internet/WAN.
- **Trusted networks only.** See the threat model below.

### Threat model

**The mesh assumes the LAN it runs on is physically secure and that no untrusted device is allowed to connect to it.** Every device on the network is trusted. There is no authentication and no encryption, so anything that can reach the mesh port can read the replicated usage history (including machine names, working directories, and branch names) and add records to it.

**The mesh ID is for identification and routing, not security.** It lets several meshes run on the same subnet without corrupting each other's databases. It is not a password: nodes send it in plain text when they scan and sync, and it is not meant to keep anyone out.

Where that assumption does not hold, such as on public, guest, or shared Wi-Fi, turn the mesh off before connecting (**Leave** in the dashboard, or the `disable` command). Never expose the mesh port to the internet; restrict it to your LAN/VM subnet with your [firewall](#firewall).

### What is shared

| Data | Synced? |
| ---- | ------- |
| Turns: tokens, model, directory, branch, time, and how often each tool was used | Yes, in full |
| Hourly totals | Yes, including for turns that were purged |
| Machine ID and name | Yes |
| Individual tool calls, including tool inputs such as the commands Claude ran | **No.** They stay on the machine that made them |

Versions up to 0.0.5 did sync tool inputs. Updating removes them from the data a machine offers to others, but rows that already reached another machine stay in that machine's `tool_calls` table.

### Updating a mesh

Every time a node connects or reconnects to another, both state their version. If the versions differ, or one does not state it, they do not sync, and the dashboard shows a warning naming the machines that need the update. A ⚠ also appears in the header indicator. Versions up to 0.0.5 do not state theirs when they connect, so they always count as outdated.

Nothing is lost in the meantime: each machine keeps recording its own usage. Once all of them run the same version they catch up on their own.

### Machine IDs

Each machine gives itself a random ID on first use, stored in `~/.claude/drachometer-machine.json` together with its host name; a machine that was already in a mesh keeps its node ID. The ID is not derived from hardware. A hash of the operating system's own installation ID is stored next to it, so if `~/.claude` is copied to another computer, that one notices and gets a new ID.

A cloned disk or VM image can share both. When two such machines meet, they refuse to sync and the dashboard says so. Run this on one of them, then restart its dashboard server:

```powershell
python "$HOME/.claude/hooks/drachometer/drachometer_mesh.py" new-machine-id
```

### How it works

- Every turn the hook writes also appends an immutable event to an append-only `oplog`, keyed by a **content hash** so applying the same event twice is a no-op.
- Hourly totals are written only by the machine they describe and carry a revision number, so peers fetch just the rows that changed.
- Nodes gossip over plain HTTP using **pull-based anti-entropy**: a node compares a fingerprint of the events it holds from each origin with its peers' and fetches only the events it is missing. No broker and no third-party dependencies.
- Every gossip round, each node also re-announces itself to every peer it knows (a heartbeat) and, once a peer has been unreachable for a few rounds, rescans the subnet that peer used to be on. Together these recover a peer whose address changed (e.g. a VM's NAT subnet was regenerated) as long as at least one side can still reach the other. The address a node announces is worked out per peer and per round, and a peer's old address is dropped once that machine answers at a new one.
- Because each Claude Code session runs on a single machine, `session_id` partitions writes by node, so merging is a conflict-free **union**. The rare case of the same turn re-logged is resolved last-writer-wins by timestamp.

### Enabling it (from the dashboard)

Open the dashboard, click the **hamburger menu (☰)** to the left of the logo (this opens the Settings modal), and switch to the **Mesh Network** tab — or just click the "peers connected" pill when you already belong to a mesh. The Mesh tab:

- **Scans all local subnets on every enabled NIC** for other Drachometer nodes. Nodes running *your* mesh are matched by id; nodes on other meshes are listed by address only.
- **Join an existing mesh:** paste the mesh share string (`<mesh-id> <lan-ip>:<port>`) into the "Join by mesh id" box. Ask the mesh owner for theirs; it's one click to copy on their side. With only the id, this machine scans its local subnets until it finds a node of that mesh: at once, then after one minute, then at doubling intervals of up to an hour. A scan covers up to 4,096 addresses, starting with the network that has the default route. Nodes on other subnets, or listening on another port, need the address. The id keeps separate meshes on the same LAN from merging; it is [not a secret](#threat-model).
- **Create a new mesh:** give it a name and a new mesh id like `home-a1b2c3d4` is generated.
- **Listen interface:** choose which NIC/subnet accepts mesh connections (all interfaces, loopback only, or a detected address); applying a change restarts the listener and updates the advertised address to match. With "Loopback only" no other machine can fetch this one's usage, though it still fetches theirs. If the chosen address is no longer one of this machine's, or the port is taken, the dashboard shows a warning, and the node keeps trying to listen while it goes on fetching from its peers.
- **Leave:** stop replicating. History is preserved and your node identity is kept for re-joining later.

Only **one mesh can be joined at a time** — joining or creating a mesh automatically leaves the current one, even if it has no active peers.

### Header status indicator

When you belong to a mesh, a small indicator appears just to the right of **Drachometer** in the header:

- a **gray/green dot** — green when at least one peer is connected, gray otherwise;
- a **sync icon** that animates while a sync round is in progress, plus the usual success/failure icons;
- **`{n} peer(s) connected`**;
- a **⚠** when a machine is refused, for example because it runs another version.

Clicking any part of the indicator opens the Settings modal on the Mesh tab, which also shows mesh details: active peers on the current network, your one-click share string (mesh id + this machine's address), the current listen binding, current-mesh uptime, and the mean time between a new record and its complete propagation to all active nodes (rolling window of the last 15 records).

### Command line (optional)

The same operations are available from the installed mesh script if you prefer a terminal:

```powershell
python "$HOME/.claude/hooks/drachometer/drachometer_mesh.py" discover        # scan LAN for meshes
python "$HOME/.claude/hooks/drachometer/drachometer_mesh.py" init --name home # create a mesh
python "$HOME/.claude/hooks/drachometer/drachometer_mesh.py" join home-a1b2c3d4 --peer 192.168.1.10:9874
python "$HOME/.claude/hooks/drachometer/drachometer_mesh.py" leave           # leave the current mesh
```

Options: `--mesh-port` (default `9874`), `--advertise HOST` (the address peers use to reach this node, kept as given even if it is not one of this machine's; detected automatically if omitted), and repeatable `--peer HOST:PORT` seeds. The mesh server starts automatically with the dashboard server.

Joining a node that already has history is safe: its existing rows are **backfilled** into the oplog and replicate to peers, while peers' history flows back — so two independently-created clients converge to the union.

### Maintenance

```powershell
python "$HOME/.claude/hooks/drachometer/drachometer_mesh.py" status          # config, oplog counts, peer reachability
python "$HOME/.claude/hooks/drachometer/drachometer_mesh.py" import OTHER.db  # merge an offline database file
python "$HOME/.claude/hooks/drachometer/drachometer_mesh.py" compact --dry-run  # preview retention-based oplog compaction
python "$HOME/.claude/hooks/drachometer/drachometer_mesh.py" migrate         # sync mesh schema metadata after upgrades
python "$HOME/.claude/hooks/drachometer/drachometer_mesh.py" new-machine-id  # give a cloned machine its own ID
python "$HOME/.claude/hooks/drachometer/drachometer_mesh.py" disable          # stop replicating (history preserved)
```

### Self-test

Verifies that the replication engine behaves according to spec by simulating a complete two-node mesh — handshake, discovery, and bidirectional record exchange — entirely in a sandbox:

```powershell
python "$HOME/.claude/hooks/drachometer/drachometer_mesh.py" self-test        # human-readable check report
python "$HOME/.claude/hooks/drachometer/drachometer_mesh.py" self-test --json # machine-readable report (exit code 0/1)
```

The simulation is fully self-contained and headless: both simulated nodes run the real mesh HTTP handler on ephemeral loopback ports with throwaway databases in a temp directory and a throwaway mesh id. Your real database, mesh configuration, and mesh log are never read or written, so it is safe to run whether mesh is enabled, disabled, or unconfigured. It runs in well under a second and checks, among other things:

- discovery reports whether a presented mesh id matches, and matches only for the right mesh;
- the handshake proves node identity, and every data endpoint rejects a wrong mesh id (403);
- initial sync converges both nodes' oplogs in both directions, and replicated turns project faithfully;
- new records emitted mid-test propagate with their tool counts, while tool inputs stay on the machine that made them;
- hourly totals reach the peer and outlive a purge;
- a node with another version, or none, is refused;
- last-writer-wins (a newer update replaces, a stale one is suppressed) and re-syncing applies nothing;
- reserved `__dunder__` session ids never materialize on peers;
- every stored event's id equals its content hash, and an event with a forged id is refused end-to-end.

A failed check prints the specifics; use `--json` in scripts or CI (the command exits non-zero on any failure).

### Phase 2 hardening

The mesh config file (`~/.claude/drachometer-mesh.json`) now supports operational tuning such as:

- `log_level` (`debug`, `info`, `warning`, `error`)
- `max_retries` and `retry_backoff_seconds` for transient peer failures
- `retention_days` and `retention_keep_per_origin` for safe oplog compaction
- `compress_payloads` to reduce the size of replication traffic over the LAN

The status command also reports basic health signals (peer reachability, replication lag, dedupe rate, conflict rate, and failed sync attempts) so you can spot unhealthy peers before they drift too far apart.

### Firewall

Allow inbound TCP on the mesh port (default `9874`) **only from your LAN/VM subnet**. Example (Windows PowerShell, adjust the subnet):

```powershell
New-NetFirewallRule -DisplayName "Drachometer mesh" -Direction Inbound -Protocol TCP `
  -LocalPort 9874 -RemoteAddress 192.168.1.0/24 -Action Allow
```

### Recovery

A new or long-offline node converges automatically on the next gossip round — its first anti-entropy pass pulls the full event history (the bootstrap snapshot), and subsequent rounds catch up incrementally. If a node's database is lost, reinstall, re-`join` the mesh with the same mesh id, and it will re-pull everyone's history, including the hourly totals its peers hold. Diagnostics are written to `~/.claude/drachometer-mesh.log`.

## Keep-Alive Scheduled Task (Windows, Optional)

> **Status:** Opt-in, run manually. Not part of the installer and unrelated to logging — it just keeps your 5-hour usage window rolling.

Claude's 5-hour usage window only starts counting from your first prompt, so any gap between logon and that first prompt — or between one window expiring and your next prompt — is dead time that never counts toward a window. [`scripts/Install-ClaudeRunner2049.ps1`](scripts/Install-ClaudeRunner2049.ps1) sets up a Windows Scheduled Task that keeps a background loop checking in every minute, so a fresh window starts ticking within a minute of the last one expiring — without needing you to lock your screen or log on again to trigger it (see the caveat below on how long that holds without either).

Run it once, elevated (it self-elevates via UAC if needed):

```powershell
powershell -File scripts\Install-ClaudeRunner2049.ps1
```

It registers a scheduled task named **Claude Runner 2049** that:

- Triggers at logon and on session unlock, running as your user account (no stored password).
- Runs `C:\tools\startup\Claude Runner 2049.vbs`, which checks every minute (for up to 24 hours per instance) whether 5+ hours have passed since the last recorded ping — reading/writing that timestamp to `C:\tools\startup\claude-runner-last-ping.txt` — and if so, sends `claude --safe-mode --no-session-persistence --disable-slash-commands --effort low --model haiku -p hi`.
- Allows multiple instances to run at once (`MultipleInstancesPolicy=Parallel`), so a stale "still running" state can never block a fresh start; each instance also kills any older copies of itself on startup (matched by command line via WMI, using process creation time — not PID, which Windows recycles) so normally only one loop is ever actually doing the work.
- Keeps running on battery power — laptops that hop between AC and battery all day shouldn't lose keep-alive coverage over it.
- Detects an expired OAuth session (the "Failed to authenticate" error Claude Code's first run of the day can hit) and opens a visible, interactive `claude` window for you to sign back in; the timestamp file is only updated once a ping actually succeeds, so a failed ping keeps retrying instead of going quiet for 5 hours.

> **Caveat:** each instance checks for up to 24 hours before exiting, and only logon/unlock restarts it. If you stay logged in and unlocked for more than 24 straight hours, checks stop until your next logon/unlock. In practice this shouldn't come up — everyone locks their workstation at least once a day for a break — but it's worth knowing about.

This is a personal convenience script, independent of Drachometer. The `--safe-mode` flag disables hooks (along with plugins, skills, MCP servers, and CLAUDE.md), and `--no-session-persistence` skips writing a transcript to disk at all — so Drachometer's Stop hook never fires for these pings, and there'd be nothing for it to read even if it did. That's deliberate, for two reasons: every active feature (hooks, skills, MCP, etc.) burns extra tokens the ping doesn't need, and Drachometer's dashboard is meant to reflect your deliberate, active usage — not a background job's minimal keep-alive traffic. Nothing about this script requires Drachometer to be installed.

## Files

```
drachometer-install.bat             # Double-click installer (Windows zip)
drachometer-install.ps1             # Network installer bootstrap (Windows PowerShell)
drachometer-install.py              # Installer script
drachometer-install.sh              # Network installer bootstrap (Mac/Linux/WSL2)
hooks/drachometer-log-usage.py      # Hook script (Stop + PostToolUse events)
drachometer-serve-dashboard.py         # Dashboard server (auto-launched by hook)
drachometer_mesh.py                 # Mesh replication library + CLI (opt-in, LAN/VM)
drachometer-dashboard.html             # Browser dashboard (sql.js + Chart.js)
drachometer-pricing.json            # Per-tier model pricing (single source of truth)
drachometer-version.json # App version + GitHub release metadata
drachometer-logo.svg    # Logo / favicon artwork
migrations/                         # SQL schema migrations, applied automatically on install/upgrade
scripts/drachometer-update-pricing.py             # Scrapes Anthropic pricing -> drachometer-pricing.json
scripts/Install-ClaudeRunner2049.ps1  # Optional Windows scheduled task (see Keep-Alive Scheduled Task)
.github/workflows/release-package.yml # Publishes the release zip asset
.github/workflows/update-pricing.yml  # Weekly pricing refresh (commits drachometer-pricing.json)
.github/workflows/prepare-release.yml # Bumps version, tags, and opens a draft release
```

## Installed Locations

After install, the source folder can be deleted. Everything runs from:

```
~/.claude/hooks/drachometer/drachometer-log-usage.py    # Hook script
~/.claude/hooks/drachometer/drachometer-serve-dashboard.py # Dashboard server
~/.claude/hooks/drachometer/drachometer_mesh.py         # Mesh replication library + CLI
~/.claude/hooks/drachometer/drachometer-dashboard.html     # Dashboard
~/.claude/hooks/drachometer/drachometer-pricing.json    # Per-tier model pricing
~/.claude/hooks/drachometer/drachometer-version.json    # Installed version metadata
~/.claude/drachometer.db          # SQLite database
~/.claude/drachometer-machine.json # This machine's ID and name
~/.claude/drachometer-mesh.json   # Mesh config (only if mesh is enabled)
~/.claude/drachometer-mesh.log    # Mesh diagnostics (only if mesh is enabled)
~/.claude/settings.json           # Hook registrations (merged, not replaced)
```

## Viewing the Dashboard

Open **[http://localhost:9873/drachometer-dashboard.html](http://localhost:9873/drachometer-dashboard.html)** in your browser.

The server starts automatically on your first Claude Code session after install. If the server isn't running, just start any Claude Code session and it will launch.

You can also open `drachometer-dashboard.html` directly in a browser and drag-and-drop the database file (`~/.claude/drachometer.db`) onto it.

## Uninstalling

1. Remove the `Stop` and `PostToolUse` entries that reference `drachometer-log-usage.py` from `~/.claude/settings.json`
2. Delete the installed directory and database:
   ```bash
   # Mac / Linux / WSL2
   rm -rf ~/.claude/hooks/drachometer/
   rm ~/.claude/drachometer.db ~/.claude/drachometer-machine.json
   ```
   ```powershell
   # Windows PowerShell
   Remove-Item -Recurse -Force "$HOME/.claude/hooks/drachometer/"
   Remove-Item "$HOME/.claude/drachometer.db", "$HOME/.claude/drachometer-machine.json"
   ```
3. If you enabled mesh replication, also remove its config and log:
   ```bash
   # Mac / Linux / WSL2
   rm -f ~/.claude/drachometer-mesh.json ~/.claude/drachometer-mesh.log
   ```
   ```powershell
   # Windows PowerShell
   Remove-Item -Force "$HOME/.claude/drachometer-mesh.json", "$HOME/.claude/drachometer-mesh.log" -ErrorAction SilentlyContinue
   ```

## Requirements

- Python 3.10+
- Claude Code
