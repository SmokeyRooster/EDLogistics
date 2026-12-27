# EDLogistics v2.5.7 — Live Carrier Jumps & Colonization Suite

A GPU-accelerated Windows desktop dashboard for **Elite Dangerous** built with Microsoft Edge WebView2. Monitor Fleet Carrier and Squadron Carrier jump timers in real time, coordinate Galtean Dispatch or Local Dispatch operations, run multi-carrier Group Ops on Atlas/GDR, plan multi-carrier colonization loads, plot Neutron and Colonization routes, and manage hauling manifests, system builds, System View, and Nexus chains with Raven Colonial, Ananke/Atlas, EDDN, and EDSM integration.

> For detailed step-by-step operating instructions, see **[USER_GUIDE.md](USER_GUIDE.md)**.

---

## What's New in This Release

- **Plugin tabs**: a plugin can add its own tab, call its own code from it, and use your Raven Colonial commanders. See [PLUGINS.md](PLUGINS.md).
- **Ignore commanders**: choose in **`☰ → Setup`** which commanders are sent to Atlas / GDR. A bar appears when your key does not cover one.
- **Slot counts**: enter what you read in the system map under **System View → Slot counts**.
- **Load plans** from the planner and sites registered from the app are sent to the GDR, visible to you.
- The app no longer limits how fast it sends below what the server allows.

### 2.5.4

**Updating from 2.5.2 or 2.5.3:** Update & Restart does not work in those versions. Download this release from GitHub by hand, once, and extract it over your old folder. Your settings are kept.

- **Self-update fixed**: Update & Restart now downloads, installs and reopens the app.
- **Plugins**: add Python plugins in the `plugins` folder and switch them on under **`☰ → Setup`**. See [PLUGINS.md](PLUGINS.md). A plugin can read your files and API keys, so only use ones you trust.
- **GDN Uplink**: ship status is sent while you play; system names on signal scans are correct; old-journal import no longer stalls on a commander that is not linked to your key.
- **Manifests**: remaining loads are recalculated when a commander picks up cargo that differs from the plan.

### Earlier

- **Group Op Speedrun Coordinator & Admin Panel (`group_op_sync.py`)**:
  - Connects to `https://gdr.projectgaltea.org/api/group-op` with optional `X-Api-Key` support.
  - **Create / Close Group Op** directly from the UI (with Raven Colonial build prefill, pack mode, lease settings, and optional sealed Discord webhook).
  - **Admin Panel** for organizers: adjust lease times, pack mode, targets, carrier tiers/active toggles, stock baseline & test-op reset, **Raven Colonial Import** (preview & apply targets/carriers/stock), and per-assignment **Release** / **Reassign**.
  - Auto-detects multibox commanders and `Loadout` cargo capacities, supports batched **Claim Manifests (All Selected Ships)** and per-ship carrier overrides, automates live journal **Pickup** (`MarketBuy` / `Cargo.json`), **Deliver** (`ColonisationContribution` with **Auto-Claim Next**), and **Depot Reconcile** (`ColonisationConstructionDepot`), and provides an **Emergency Drop / SOS** modal (with auto-`Died` detection).
- **Online Heartbeat (`heartbeat_sync.py`)**:
  - Sends lightweight `ananke-heartbeat/v1` status beats every ~30s while running (plus a clean `shutdown` beat on exit) when an **Ananke / Atlas API Key** is configured.
- **Carrier Load Mission Planner — Active Missions Tab**:
  - View, copy URLs for, and delete existing Raven Colonial `fc_loading` missions directly inside the **Load Mission Planner** modal.
- **GitHub Releases Auto-Updater (`updater.py`)**:
  - Automatically checks GitHub Releases for newer versions on startup (or manually via **`☰ → Check for Updates`**), downloads and verifies the release archive, and restarts cleanly while preserving `user_config.json`, logs, and caches.
- **Navigation Tab**:
  - Dedicated **Navigation** tab with **Colonization** and **Neutron** modes, Ananke route plotters, clipboard/URL import, `NavRoute.json` import & mid-route Re-Route, **Export CSV**, **Export to Nexus**, live ship range/fuel/FSD telemetry, and **Auto-Copy Next System on StartJump**.
- **Community Data Sync (EDDN / EDSM / Ananke)**:
  - Opt-in **EDDN**, **Ananke / Atlas Ingest** (`/api/edmc/batch` with `/api/v2/ingest/batch` probe), and per-CMDR **EDSM** syncing in **`☰ → Setup`**.
- **Themes**:
  - 5 persistent color themes (**Default**, **Piracy**, **Miner**, **Combat**, **Emissary**) with themed UI controls across tabs and modals.

---

## System Requirements & Installation

1. **Operating System**: Windows 10 or Windows 11 (64-bit).
2. **Microsoft Edge WebView2 Runtime**: Pre-installed on Windows 11 and most Windows 10 systems. If the app does not open, install the **Evergreen Standalone Installer** from Microsoft's WebView2 Runtime download page.
3. **Extract the Archive**:
   - Extract the entire `EDLogistics-v2.5.7.zip` folder to a **writable** location (for example, `C:\Games\EDLogistics\` or your Desktop).
   - If you extract into a read-only location such as `C:\Program Files\`, EDLogistics automatically stores settings and logs in `%LOCALAPPDATA%\EDLogistics\`.
4. **Launch**:
   - Double-click `EDLogistics.exe`.
   - *Note*: Because this is an unsigned community executable, Windows SmartScreen may show a warning on first launch. Click **More info → Run anyway** if prompted.

---

## First-Time Setup

- **Journal Folder**: On startup, EDLogistics automatically detects and watches your Elite Dangerous Saved Games journal folder (e.g., `%USERPROFILE%\Saved Games\Frontier Developments\Elite Dangerous`, including relocated Saved Games folders).
- **Multiple Accounts, Custom Carrier Names & API Keys**:
  - Open **`☰ → Setup`** to add extra journal folders (for alt/multibox accounts), click **Read from Journals** to discover Carrier IDs from your logs, set custom carrier display names, auto-fetch carrier names from Raven Colonial, enter your **Ananke / Atlas API Key**, or configure **Raven Colonial Auth** (CMDR name + API key for In-Flight ship cargo).
- **Raven Colonial Live Sync & Community Data Sync** *(optional)*:
  - In **`☰ → Setup`**, configure per-CMDR API keys (with **Verify** check) and toggle **Ship Cargo**, **Build Contributions & Needs**, and **Fleet Carrier Cargo & Market** syncing.
  - Optionally enable **Community Data Sync (EDDN / EDSM / Ananke)** for EDDN uploads, **Ananke / Atlas Ingest** (using your Ananke API key), and EDSM uploads (leave EDDN OFF if you already run EDMC or EDDiscovery).
  - *Note*: If you also run **SrvSurvey**, disable SrvSurvey's Raven Colonial sync to avoid duplicate updates.
- **Discord User ID** *(optional)*:
  - Open **`☰ → Set Discord User ID`** to set your Discord ID for the `/addscore` command bar.

---

## Tab 1 — Fleet Management (Dashboard & Dispatch)

### Dashboard
- **Live Jump & Cooldown Timers**: Tracks active jump countdowns (highlighted in **light blue**, switching to **Yellow** at 10:00 and **Red** at 3:20) and 10s-aligned post-jump cooldowns across multiple Fleet Carriers and Squadron Carriers.
- **Cargo & Tritium Depot**: Shows live **Cargo** (`Filled | Reserved | Free`) and **Tritium Depot** tonnage on each carrier card, color-coded by High / Medium / Low thresholds. Click **Tritium Config** in the top bar to customize colors and tonnage thresholds.
- **Persistent Location & Routes**: Displays both `System:` and last-known `Body:` on each compact carrier card, and persists carrier routes across restarts.
- **Custom Audio Chimes**: Pre-packaged with **Jump Complete** and **Ready for Next Jump** chimes; customize or mute via **`☰ → Setup / Chime Settings`**.
- **Per-Card Actions**: Copy Discord timestamps (`<t:unix:R>` / `<t:unix:T>`), system names, or routes; open **Set Carrier Route** with Ananke routing, **Frequent Route Systems**, **Flip Route**, **Clear Route**, `NavRoute.json` / URL import, and `◀` / `▶` hop navigation.
- **Extra Tools (`☰`)**: View All Carriers, Rescan Journals, Clear Complete / Clear List, and **Check for Updates**.

### Dispatch (Galtean Dispatch Portal & Local Dispatch)
- **API Key & Non-Member Local Dispatch**: Connect your Galtean Dispatch API key in **Galtean Dispatch**, or use **Dispatch** (Local Dispatch) with Raven Colonial and **Load Mission Planner**.
- **Fleet Status & Assignments**: Group carriers by **Free / Loaded / Busy**, sort alphabetically or by last activity, view live location/body/jump/cooldown, **View Hub**, **Set Route** + **✓ Route Set**, **✓ Market set** / **Market not set** badges, **Route To Hub** / **Request Reload**, **Undeploy**, and **Actions**.
- **Available Hub Jobs**: Claim jobs with free carriers, inspect **Commodities**, **Request Reload**, **Mark Deployed**, **Hub Stats**, and **Planned Carrier Load Missions** created from **Load Mission Planner** (which now also includes an **Active Missions** tab to manage existing `fc_loading` pages).
- **Bridge Route, Reload Queue & Defaults**: **One-click Set Route** (the app finds the last hub and 500 LY stops on the bridge, uses Ananke for legs off the bridge, and offers **Edit** / **Undo**), view active-build progress and click **Build**, open **Open Reload Queue**, and configure **Reload Defaults & Carrier Raven Links**.
- **Fleet Finance**: Credits on each of your carriers and held by each owning commander, with carrier, commander and grand totals, read from your journals.

---

## Tab 2 — Colonization Suite

1. **Carrier Load**:
   - Click **Setup** to open **Stations & Market Data**. It lists the markets in your commanders' system, taken from the GDR (with your Atlas key) and your own captured markets, with `1`–`100` priority sliders and **Exclude** toggles. Manifests buy in that system, closest first within your priorities; a market outside it is used and listed only for commodities the system does not sell. **Manual Fallback Stations & Economies** are used when there is no market data.
   - Paste a Raven Colonial link into **Raven Colonial URL:** and click **Generate Manifest** to build an optimized multi-ship, multi-trip hauling plan with live **Picked Up**, **Under**, **Over**, and **Delivered** highlights, inline editing, **Export CSV**, and **Clear Manifest**.
2. **System Build**:
   - Paste a Raven Colonial build link (`#build=...`) and click **Load / Refresh** to monitor remaining commodities, linked Fleet Carriers, **In-Flight (t)** ship cargo, and **Link Commanders** / **Link Defaults**.
3. **System View**:
   - View planned and active builds in a system, click **Go to System**, **Colonize**, **Colonize Next**, **Copy URL**, or **Build**.
4. **Nexus**:
   - Paste a Raven Colonial Nexus link (`#nexus=...`) to view active systems, compact build chips, linked Fleet Carriers, **Colonize**, **Copy URL**, and **Build**.
5. **Group Op**:
   - Connect to an op via Web App / GDR URL + Op Code, manage multibox commander rosters, claim/pickup/deliver/reconcile automatically from live journals, trigger **Emergency Drop / SOS**, or use the **Create Op** and **Admin Panel** tools (with Raven Colonial build import) when authorized.
6. **`/addscore` Bottom Bar**:
   - Choose a time window (`1h`, `6h`, `12h`, `24h`, `7d`) to tally carrier deliveries and copy a ready-to-paste Discord `/addscore` command.

---

## Tab 3 — Navigation

- **Colonization Mode**: Manage named colonization chains (`New Chain` / `Rename` / `Delete`), plot via Ananke (**Plot (14.99 LY)**), import from `NavRoute.json` or clipboard/Atlas share links, track scouted/remaining systems, **Export CSV**, and **Export to Nexus**.
- **Neutron Mode**: Plot Neutron routes via Ananke (**Plot Neutron** with **Ship Range** autofill, `4x Standard` / `6x Caspian`, and **Primary Only**), import share links, mid-route Re-Route, **Frequent Routes**, **Auto-Copy Next System on StartJump**, and live **Fuel Level** & **FSD Integrity** telemetry.

---

## Troubleshooting & Logs

- Logs are written to `logs\webview2_dashboard.log` next to `EDLogistics.exe` (or in `%LOCALAPPDATA%\EDLogistics\logs\` if the app folder is read-only), with automatic log rotation.
- Use **`☰ → Open Log Folder`** or **`☰ → Export Diagnostics...`** when reporting an issue (exported diagnostics automatically redact your Ananke API key, Raven Colonial API key, Discord User ID, and Group Op URL/code).
- *Privacy Note*: Log files may contain local Windows folder paths (including your Windows username). Review or redact paths before sharing logs publicly.

---

## Credits & Acknowledgements

- **SrvSurvey** ([njthomson/SrvSurvey](https://github.com/njthomson/SrvSurvey)) — Created by **njthomson** and SrvSurvey contributors. EDLogistics' Raven Colonial Live Sync (`ravencolonial_sync.py`), Fleet Carrier cargo/contribution sync behavior, and colonization cost/protocol compatibility are based on SrvSurvey's open-source implementation and design.
- **Project Galtea / Ananke / Atlas / GDR** — For Fleet Carrier & colonization routing, Galtean Dispatch, Group Op, and Galtean Data Repository (GDN Uplink) APIs.
- **Raven Colonial** — For colonization project tracking and build coordination APIs.
