# VeloGet

**VeloGet** is an open-source, precision-engineered Windows desktop download manager built in Python and PySide6 with native Windows acrylic glass, multi-segment adaptive HTTP(S)/FTP/HLS transfers, expired-link renewal with resume preservation, video quality selection, browser integration, scheduled queues, and offline site grabbing.

## Install on Windows

Run [VeloGet-Setup-3.0.0-x64.msi](https://github.com/RHT2030/VeloGet/releases/download/v3.0.0/VeloGet-Setup-3.0.0-x64.msi). It installs VeloGet for the current user, creates Start Menu and desktop shortcuts, and includes the Chromium and Firefox extensions. The default installation folder is `%LOCALAPPDATA%\Programs\VeloGet`. The installer is unsigned.

By default, VeloGet starts in the system tray at Windows sign-in, watches for copied download links, and shows a completion window with the filename, size and save location. Open **Settings → Integration** to change startup or link detection. Open **Settings → Transfers** to change completion notifications.

### What's new in 3.0.0

- Open **Torrents** or press **Ctrl+T** to review a magnet link or local `.torrent` file. Choose the destination before importing, select files and priorities, and set independent download, upload and seeding limits. Progress includes pieces, peers, seeds, tracker health and ETA. Recovery opens paused.
- Right-click a magnet link in the Chromium or Firefox extension and choose **Download with VeloGet**. To open ordinary magnet clicks directly in VeloGet, choose it for MAGNET in Windows Settings → Apps → Default apps. The installer offers VeloGet as a handler and leaves existing defaults intact.
- **Speed limit** now has five direct transfer profiles. **Download health** in a transfer's context menu explains current caps, queue holds and resume support. **Find identical files** in the main menu compares completed files by size and SHA-256 without deleting anything.
- Large queues draw the visible rows first, reuse parsed duplicate identities and save smaller snapshots. Network reads are batched when data is ready. See the [benchmark report and product comparison](https://github.com/RHT2030/VeloGet/blob/main/docs/performance-3.0.md).
- Automatic update checks remain limited to once per day. You can still check manually.

**BitTorrent privacy.** Reviewing a local file is offline. Fetching magnet metadata and starting a transfer can expose your IP to peers and trackers. Peers may receive data while you download. Post-download seeding, DHT and peer exchange are off by default. For trackerless magnets, enable DHT under Network & seeding before fetching metadata. Only download files you have permission to share. A torrent is saved in its own folder. Removing it from the list keeps the files. Direct download proxies, quota, automatic antivirus scanning and speed caps do not apply to the separate peer-to-peer engine.

### Changes in 2.0.5

VeloGet checks the official GitHub repository for stable releases at most once every 24 hours while the installed app runs. The check time survives restarts, including failed checks. Use **Menu → Check for updates** or the tray menu to check immediately.

A new version appears in the app and triggers a Windows notification once per release. Select **View update** to see the release notes. VeloGet downloads the Windows installer in the background by default and verifies its size and SHA-256 against GitHub. Choose **Install and quit** when your transfers are finished.

In **Settings → Integration → VeloGet updates**, you can also select manual checks, notifications only, or automatic installation on quit. Automatic installation requires a verified download, an idle app and a normal exit. Closing to the tray leaves VeloGet running. After updating, reload your unpacked browser extension to use the new files.

### Changes in 2.0.4

- **Fixed Chrome's 16-second timeout.** When automatic handoff is active, VeloGet confirms the desktop connection and stops the eligible Chrome download before checking the link or waiting for your decision. This prevents a buffered file from being saved while a Drive permission prompt or download window is open.

- **Review before downloading.** The desktop app opens Download File Info for every captured browser transfer. Choose Start Download, Download Later or Cancel. Starting a file opens its progress window before the transfer begins.
- **No silent browser fallback during strict handoff.** If a paired, running VeloGet cannot verify an intercepted file, the extension holds the transfer and explains the problem. Retry when available or cancel. Closing the attention tab or allowing it to expire cancels the pending transfer.
- **More file types and better timing.** Updated capture defaults cover unfamiliar file extensions. The extension gives slower servers more time to reply and identifies downloads that cannot be replayed outside the browser.
- **Private Google Drive files.** When a supported link needs your signed-in session, choose **Connect Google Drive** and grant access to the Drive download host once. Chrome handles authentication and streams the file to VeloGet without passing along your cookies. Leave the transfer tab open until the download finishes. The current limit is 8 GiB per private transfer, and interrupted downloads need a fresh request from Drive.

**Upgrade** — Quit VeloGet from the system tray, run the MSI, reopen VeloGet and reload the installed extension at `chrome://extensions` or `edge://extensions`. In Firefox, reload the temporary add-on. Confirm version 3.0.0 and check that automatic handoff is enabled.

Chrome and Firefox control what extensions can intercept. Private windows, explicit exclusions, other extensions, browser security checks and files that already finished can prevent capture. When the desktop app is offline, the browser can still download normally. See the [extension guide](browser-extension/README.md).

### Changes in 2.0.2

- VeloGet now checks the queue, completed history and destination before adding downloads. Skip duplicates or deliberately save another copy. Matching Drive file IDs are recognized across different links. Other sites keep meaningful query parameters.
- Eligible Google Drive downloads prompt even if automatic start is enabled. If the desktop app cannot verify a supported Drive transfer, the extension offers to continue in the browser or cancel. Private browsing, exclusions and browser safety checks still apply.
- Chromium pauses eligible files earlier and retries missing download details. A completed browser file is kept if it wins the race. Browser transfers retain protection against login pages after restart and check the final file size when the server streams without a length.

### Changes in 2.0.1

- Faster batch queueing and lower background activity for scheduled and paused queues. Separate download windows keep updating when the dashboard is minimized.
- Stricter integrity checks for compressed downloads and HLS byte ranges. Long HLS playlists now use a bounded pool of workers.
- Improved queue save ordering, browser pairing, cross-site request privacy and Windows file metadata. New browser downloads with pending scans or suspicious filenames stay in the browser.

VeloGet retains original URLs, including query parameters, in local queue history so downloads can resume. Queue exports can also include signed links and notes. Share those files only with trusted recipients. After upgrading, reload the unpacked browser extension so it uses the updated files.

### Connect Chrome

1. Enable the browser connection in VeloGet's settings. Open Chrome's extensions page, enable Developer mode, and load the installed `Browser Extensions/Chromium` folder.
2. Open **Menu → Setup guide** in VeloGet and open the extension popup. Each guide session permits one new pairing for up to five minutes. Existing paired browsers keep working. You can also paste the token shown by VeloGet into the extension. Right-click a link and choose **Download with VeloGet**. You can disable automatic handoff in the popup.
3. On a video site, open the extension popup and enable the video picker for that site. Play the video and choose a rendition from the small player control. See the [browser extension guide](browser-extension/README.md) in the source tree, or `Browser Extensions/README.md` in the Windows packages.

## Key Features

- **Precision Instrument Interface:** 360° 8-segment live orbital byte-range dial (60 FPS HiDPI cached bezel) with per-worker hover inspection, 60-second throughput oscilloscope, 1-click speed-limit switch bank (`∞ / 25M / 10M / 2M / HOLD` + header `Turn off` button), 1-click **antivirus** & **Bridge** toggles, color-coded file-format vector icons (including `Subtitles`), and **4 Calibre Editions** (*Obsidian Vermilion*, *Warm Brass*, *Titanium Ice*, *Emerald Calibre*) in both Light and Dark Windows Acrylic glass.
- **Universal Browser Auto-Capture (v2.0.0):** Automatically captures ISOs, subtitles (`.srt`, `.vtt`, `.ass`, `.ssa`, `.sub`, `.ttml`), archives, documents, installers, audio, and video—even from signed/tokenized query URLs, CDN redirects, compressed streams, or chunked unknown-size responses—while keeping webpage navigation untouched and enforcing confirmation + Zone.Identifier Mark-of-the-Web on installers and disk images. Optional RAM-only cookie and `Referer`/`User-Agent` forwarding supports authenticated/protected downloads.
- **Video Quality & Subtitle Picker:** Pick quality variants directly from HLS (`.m3u8`) master playlists and page `<track>` subtitle files in **Add Download** or via the browser player's **Download video** menu.
- **Zero-Copy Adaptive Engine & Parallel HLS:** Preallocated zero-copy `data.bin` staging with parallel SHA-256 resume verification, single-probe HTTP connection reuse, automatic gzip/deflate stream handling, passive FTP with `REST` resume, and parallel HTTP/1.1 Keep-Alive HLS (MPEG-TS & fMP4 `#EXT-X-MAP`, byte-range, and discontinuity playlists with segment resume).
- **IDM-Class Queue & Productivity Tools:**
  - Modal **Add Download** popup (`Ctrl+N`), URL range generator (`1–500`), public page link discovery, and remote ZIP directory preview.
  - **Proxy & Bypass Routing:** Native HTTP(S) and RFC-1928 **SOCKS5 / SOCKS5h** proxy support with hostname/wildcard/CIDR bypass rules across direct transfers, HLS, and HTTP refresh.
  - **Queue Scheduler & Completion Actions:** Recurring 24-hour local-time windows, per-queue concurrency and backoff retries, conditional HTTP refresh, and drain completion actions (notify, open local file/program, exit VeloGet, or cancellable 30s Windows shutdown).
  - **Structured Import/Export:** Export and batch-import `.wlq` (Queue JSON), IDM `.ef2`, and `.txt` URL lists.
  - **Properties & Integrity:** Per-file speed caps, notes, server validator inspection, and non-blocking asynchronous SHA-256 verification.
- **Security-First Design:** No plaintext credentials written to disk (Windows Credential Manager via `Advapi32` for saved site logins), token-authenticated loopback browser bridge (`127.0.0.1:8769`) with strict extension-origin checks, optional pre-publish Microsoft Defender / custom antivirus scanning, local-drive and symlink/junction enforcement across file operations, and bounded same-origin Site Grabber.

## Build from Source (Windows x64)

Use 64-bit **Python 3.13** with a compatible native libtorrent wheel, **Node.js** for extension tests and the **.NET SDK** for the Windows installer.

```powershell
# 1. Install build dependencies
pip install -r requirements-build.txt

# 2. Run the automated tests
node --test test_browser_extension.cjs
python -m unittest discover -v

# 3. Stage the application files for the installer
.\build.ps1

# 4. Build the Windows MSI installer
.\build-installer.ps1
```

Or launch directly from source without packaging:

```powershell
python main.py
```

## License

Created by Rahmat Rezaei. VeloGet is released under the [MIT License](LICENSE). The binary distribution includes [third-party components](THIRD-PARTY.md).
