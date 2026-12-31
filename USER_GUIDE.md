# EDLogistics v2.5.7 — User Guide

Welcome to **EDLogistics**, a GPU-accelerated Windows desktop dashboard for **Elite Dangerous** built with Microsoft Edge WebView2. This guide walks you through installation, initial setup, auto-updates, Themes, Community Data Sync, Fleet Management (Dashboard & Dispatch), Carrier Load Mission Planner, Colonization Suite (Carrier Load, System Build, System View, Nexus, Group Op), Navigation (Colonization & Neutron), and troubleshooting.

---

## 1. Installation, First Launch & Auto-Updates

### Requirements
- **OS**: Windows 10 or Windows 11 (64-bit).
- **WebView2 Runtime**: Pre-installed on Windows 11 and most Windows 10 systems. If EDLogistics does not open, install the **Evergreen Standalone Installer** from Microsoft's WebView2 Runtime download page.

### Extracting & Unblocking
1. Download `EDLogistics-v2.5.7.zip`.
2. **Unblock the archive** (recommended before extracting so Windows does not block `.dll` files):
   - Right-click `EDLogistics-v2.5.7.zip` → **Properties** → check **Unblock** → **Apply**, **or**
   - Run in PowerShell:
     ```powershell
     Unblock-File .\EDLogistics-v2.5.7.zip
     ```
3. Extract the entire folder to a **writable** location (e.g., `C:\Games\EDLogistics\` or your Desktop).
   - *Note*: If you extract into a read-only folder such as `C:\Program Files\`, EDLogistics automatically stores settings and logs in `%LOCALAPPDATA%\EDLogistics\`.

### First Launch
1. Double-click `EDLogistics.exe`.
2. Because this is an unsigned community executable, Windows SmartScreen may appear on first launch. Click **More info → Run anyway** to proceed.

### Automatic Updates (GitHub Releases)
- When a GitHub repository is configured, EDLogistics checks for newer releases automatically after startup (and manually via **`☰ → Check for Updates`**).
- When a newer version is available, click **Update & Restart** to download and install the update automatically while preserving your `user_config.json`, logs, and caches, or click **Skip This Version** / **Later**.
- Versions 2.5.2 and 2.5.3 cannot update themselves. From those, download the new release by hand once and extract it over your old folder.

---

## 2. Initial Setup (`☰ → Setup`)

Click the **`☰`** menu in the top-right bar and open **Setup** to configure your accounts, carriers, and integrations:

1. **Journal Folders**:
   - EDLogistics automatically detects your primary Elite Dangerous Saved Games journal folder (including relocated Saved Games folders).
   - If you run alt/multibox accounts with separate Windows/Saved Games folders, add extra journal folders here.
2. **Carrier Discovery & Naming**:
   - Click **Read from Journals** to scan your logs and discover Fleet Carrier and Squadron Carrier IDs.
   - Assign custom display names to your carriers or auto-fetch carrier names from **Raven Colonial**.
3. **Raven Colonial API Keys & Live Sync**:
   - Add per-CMDR **Raven Colonial Auth** (CMDR name + API key) and click **Verify** to confirm.
   - Toggle **Live Sync** options as needed: **Ship Cargo**, **Build Contributions & Needs**, and **Fleet Carrier Cargo & Market**.
   - *Important*: If you also run **SrvSurvey**, disable SrvSurvey's Raven Colonial sync to avoid duplicate updates.
4. **Ananke / Atlas API Key** *(optional)*:
   - Enter your personal Atlas API key (`Account` page on Atlas) to enable Ananke route planning, Ananke ingest, Online Heartbeat, and creating/administering Group Ops.
5. **Chime Settings**:
   - Customize or test the **Jump Complete** and **Ready for Next Jump** audio alerts (`.mp3` / `.wav`), or toggle **Mute**. **Stop Sound** silences a long sound part-way through; closing the settings window, muting, or closing the app does too.
6. **Community Data Sync (EDDN / EDSM / Ananke)** *(optional)*:
   - Toggle **Enable EDDN Uploads** (`commodity/3`, `journal/1`, `shipyard/2`, `outfitting/2`, `navroute/1`, etc.) with strict live-galaxy and schema validation. Leave OFF if you already run EDMC or EDDiscovery.
   - Toggle **Enable Ananke / Atlas Ingest** to stream live system, body, ring hotspot, station, market, and prospecting/exobiology/colonisation data to `ananke.projectgaltea.org` using your **Ananke API Key**.
   - Optionally enable **Anonymize CMDR Name on EDDN** or **EDDN Test Mode** (`/test` schemas).
   - Add per-CMDR **EDSM API Keys**, click **Test** to verify, and monitor live upload counts and responses in the status log.
7. **Discord User ID** *(optional)*:
   - Set your Discord User ID (via **`☰ → Set Discord User ID`** or Setup) so the `/addscore` bottom bar can generate ready-to-paste Discord commands.
8. **Themes (`☰`)**:
   - Choose from 5 persistent themes in the **`☰`** menu: **Default**, **Piracy**, **Miner**, **Combat**, and **Emissary**. All tabs, tables, and modals adapt to your selected theme.
9. **Commanders sent to Atlas / GDR**:
   - Every commander found in your journals is set to **Send**. Set one to **Ignore** and nothing is sent to Atlas or the GDR for them. EDDN, EDSM and Raven Colonial are not affected.
   - If your key does not cover a commander, a bar at the top offers **Ignore this commander** or **Use another key**.
10. **Plugins** *(optional)*:
   - Copy a plugin's folder into the `plugins` folder (**Open Plugins Folder**), click **Refresh**, and tick it.
   - A plugin is a program made by someone else. It can read your files, including your API keys, and use the network. Only switch on plugins from people you trust.
   - Writing one is described in `PLUGINS.md`.

---

## 3. Fleet Management — Dashboard

The **Fleet Management** tab is split into **Dashboard** and **Dispatch** sub-tabs.

### Reading Carrier Cards
Each compact carrier card displays:
- **Carrier Name & Callsign**
- **Location**: Live `System:` and persistent last-known `Body:`
- **Cargo & Tritium Depot**: Live `Cargo` (`Filled | Reserved | Free`) and `Tritium Depot` tonnage, color-coded by High / Medium / Low thresholds.
- **Jump & Cooldown Timers**:
  - Active jump countdowns are highlighted in **light blue**, switching to **Yellow** at **10:00** (when jump cancellation closes) and **Red** at **3:20** (when landing pads lock down).
  - Post-jump cooldown timers are **10-second-aligned**.

### Tritium Config & Routes
- Click **Tritium Config** in the top bar to customize tonnage thresholds and colors.
- Click **Set Route** on a carrier card to plan a route with the built-in **Ananke** route planner, manage **Frequent Route Systems**, **Flip Route**, **Clear Route**, or import from `NavRoute.json` / a route URL.
- Use `◀` and `▶` on the carrier card to step through hops, or **Clear Route** beside `◀` / `▶`. Routes persist across restarts.
- A route plotted in the **Atlas carrier plotter** shows on the carrier's card when it has no route set here: next system, departure time once requested, jumps and tritium left, and all stops. **Copy next system after each jump** is off until you tick it. It needs your GDR API key, and Atlas follows the carrier by the journal lines GDN Uplink sends.
- On the Galtean Dispatch **bridge route**, the **Deployed** badge is green for your carriers and gray for other commanders' carriers. A system where you have marked a carrier deployed is highlighted yellow, with a note, until your journals show the carrier there or a jump there requested. Unless the system is marked **Star Primary**, the carrier or its requested jump must also be at a body other than the primary star.
- Use **`☰ → Clear Complete`** to clear idle carriers and carriers at the end of their routes while preserving active routes.

---

## 4. Fleet Management — Dispatch (Galtean Dispatch & Local Dispatch)

### Galtean Dispatch vs. Non-Member Local Dispatch
- **Galtean Dispatch Members**: Enter your Galtean Dispatch API key (`gd_...`) in Dispatch settings to sync live fleet status, Hub Jobs, Reload Queue, and Bridge Route.
- **Non-Members**: Use the **Dispatch** (Local Dispatch) sub-tab powered by Raven Colonial and the **Load Mission Planner**.

### Fleet Status & Assignments
- Carriers are grouped into **Free**, **Loaded**, and **Busy** (plus **Disable** toggle on free carriers).
- Cards show live location/body, active jump/cooldown timers, **✓ Route Set** / **✓ Market set** / **Market not set** badges, **View Hub**, **Set Route**, **Route To Hub** / **Request Reload** (swaps automatically when in the Hub system), **Undeploy**, and **Actions**.
- Carrier badges on the Dispatch tab show **Free**, **Reload Listed**, **Loading** or **Loaded**, worked out from loading missions, open reloads and cargo aboard. Click a badge to set it by hand (also **Busy**); choose **Automatic** to undo.
- A red warning appears at the top when a running game has no journal of its own (this can happen when two games start at once under one Windows account). Restart that game on its own.
- **Add Reload** on a carrier in the Dispatch tab takes a pasted Raven Colonial build link and lists it in the Open Reload Queue for that carrier. If the carrier is linked to the build on Raven Colonial, progress is what is aboard it, and it shows **Loaded** when everything is. It is stored in this app only; **Remove** takes it off the list.
- **Set Route**, **Route To Hub** and **Route** save the carrier's route in one click. The app takes the carrier's current system, adds the hubs and 500 LY points between it and the destination, and asks Ananke for any leg off the bridge or over 500 LY. The green banner shows the route with **Edit** and **Undo**. A popup only appears if the route could not be worked out.
- **Fleet Finance** (Fleet Management) shows each owning commander's credits and carrier balances with a grand total. Figures are the latest your journals recorded, dated on each row. Squadron carriers appear only for the squadron leader, and ignored commanders are left out. **Set goals** gives each carrier a target balance (e.g. `1b` or `900m`); carriers below it show a **Transfer** button that copies the amount needed.
- **Open Reload Queue** shows how many reloads are open, and **Side Reloads** have their own collapsible pane. Each row shows its age and where to load; your own carriers also show which system they are in.
- Manifests choose where to buy from the system your **default build commanders** are in, so an alt logging in elsewhere does not change the stations.
- **Bridge Route** lists the systems ahead until 15 without a carrier are shown, plus every system with a carrier deployed, named on the row. **Deploy** appears only on systems without one.

### Available Hub Jobs & Load Mission Planner
- **Mark Deployed** on a hub job needs the market set and the carrier at (or with a jump requested to) the job's assigned body, not just the hub system. A yellow note shows when it is on the wrong body.
- Click **Open Load Mission Planner** to auto-pack system builds across Fleet Carriers and Squadron Carriers using Raven Colonial colony costs, body matching, and **Max Build Gap** warnings.
- Save/load plans, import/export CSVs, click **Create Loading Missions on Raven Colonial**, and use the **Active Missions** tab inside the planner to view, copy URLs for, or delete existing `fc_loading` missions.

---

## 5. Colonization Suite — Carrier Load, System Build, System View, Nexus & Group Op

1. **Carrier Load**:
   - Click **Setup** to open **Stations & Market Data**. It lists the markets in your commanders' system, taken from the GDR (with your Atlas key) and your own captured markets, with `1`–`100` priority sliders and **Exclude** toggles. Manifests buy in that system, closest first within your priorities; a market outside it is used and listed only for commodities the system does not sell. **Manual Fallback Stations & Economies** are used when there is no market data.
   - Paste a Raven Colonial link and click **Generate Manifest** for a multi-ship, multi-trip hauling plan with live **Picked Up**, **Under**, **Over**, and **Delivered** highlights, inline editing, **Export CSV**, and **Clear Manifest**.
2. **System Build**:
   - Paste a Raven Colonial build link (`#build=...`) and click **Load / Refresh** to track remaining commodities, linked Fleet Carriers, **In-Flight (t)** ship cargo, and **Link Commanders** / **Link Defaults**.
3. **System View & Nexus**:
   - **System View**: View planned/active builds, click **Go to System**, **Colonize**, **Colonize Next**, **Copy URL**, or **Build**.
   - **Nexus**: Paste `#nexus=...` to track colonization chains with compact build chips, linked carriers, **Colonize**, **Copy URL**, and **Build**.
4. **Group Op (Multi-Carrier Speedrun Coordinator)**:
   - Enter your **Op Code** (join or admin code) and **Discord Name**, then click **Connect / Sync Roster**. Group ops run on the GDR, so there is no server address to enter. **Copy Raven Link** beside the progress bar copies the build the op is using.
   - Select multibox CMDRs (auto-detected with `Loadout` cargo capacity), click **Claim Manifests (All Selected Ships)** or use per-row carrier overrides.
   - Live journals automatically fire **Pickup** (`MarketBuy` / `Cargo.json`), **Deliver** (`ColonisationContribution` with **Auto-Claim Next**), **Depot Reconcile** (`ColonisationConstructionDepot`), and **Died** auto-detection for **Emergency Drop / SOS**.
   - If a commander buys something that is not on their assignment, a warning appears, the server is told what was actually loaded, and their row shows the changed load beside the original. A smaller load than assigned is corrected when they leave the carrier.
   - Several games on one Windows account are each credited to their own commander.
   - Totals refresh about every 5 seconds while the Group Op tab is showing (every 15 seconds otherwise).
   - Carrier stock can be up to 60,000 t per commodity.
   - Organizers with an **Atlas API Key** can use **Create Op** (with Raven Colonial prefill) and the **Admin Panel** (lease/pack settings, targets, carrier tiers, **Raven Colonial Import**, test-op reset, and assignment release/reassign).
5. **`/addscore` Bottom Bar**:
   - Select a time window (`1h`, `6h`, `12h`, `24h`, `7d`) to tally deliveries and copy `/addscore`.

**Slot counts (System View)**: open **Slot counts** under the site table, type the numbers you read in the game's system map and click **Save Slot Counts**. Leave a box empty if you did not look. With **Enable Ananke / Atlas Ingest** on, they are sent to the GDR under your name.

---

## 6. Navigation (Colonization & Neutron)

- **Colonization Mode**: Manage named chains (**New Chain**, **Rename**, **Delete**), plot 14.99 LY chains via Ananke, import `NavRoute.json` or clipboard/Atlas share links, track scouted/remaining systems, **Export CSV**, and **Export to Nexus**.
- **Neutron Mode**: Select **Active CMDR**, autofill **Ship Range**, plot via Ananke (`4x Standard` / `6x Caspian`, **Primary Only**), import share links, **Reverse** / **Clear Route** / mid-route Re-Route, save **Frequent Routes**, enable **Auto-Copy Next System on StartJump**, and monitor live **Fuel Level** (`< 25%`) & **FSD Integrity** (`< 80%`).

---

## 7. Troubleshooting, Logs & Diagnostics

- **Log Location**: Logs are written to `logs\webview2_dashboard.log` next to `EDLogistics.exe` (or `%LOCALAPPDATA%\EDLogistics\logs\` if read-only), with automatic rotation.
- **Open Log Folder / Export Diagnostics**: Use **`☰ → Open Log Folder`** or **`☰ → Export Diagnostics...`** when reporting an issue (secrets and Group Op codes/URLs are automatically redacted).
- *Privacy Note*: Log files may contain local Windows folder paths (including your Windows username). Review or redact paths before sharing logs publicly.
