# VeloGet Browser Extension Guide (Chrome & Firefox)

Choose **Send link** or use the right-click menu to send a link to VeloGet.
After installation and pairing, **automatic download handoff** is on by default for eligible new direct file downloads (ISOs, disk images, subtitles, archives, documents, software installers, and media). **Find files on this page** scans the active tab only when you click it; the video & subtitle picker requires enabling for each site.

VeloGet leaves new downloads in the browser while the browser flags a suspicious filename or has a security scan pending. A cleared ISO or installer still requires confirmation in VeloGet.

## Strict handoff in 3.0.0

Once the desktop app confirms it is available, the extension cancels Chrome's native transfer before asking you to review it. This prevents Chrome's filename timeout from saving a buffered file while you decide. The extension can retry a supported link from the interrupted download record. No browser download is resumed by that retry.

Keep VeloGet running, connected and paired. Each intercepted transfer requires a decision in VeloGet before it starts. The desktop progress window opens when you choose **Start Download**. **Download Later** puts the file in the queue. **Cancel** stops the browser transfer as well.

If the app cannot verify the download, the extension shows **Download needs attention**. Retry when available or cancel. Closing the tab or letting it expire after two minutes cancels the held download. Some sites generate files only within a browser tab. VeloGet cannot reconstruct a browser-only file from its URL. Browser security checks, other extensions, private windows, explicit exclusions and downloads completed before capture can prevent handoff. An offline desktop app leaves downloads to the browser.

## Google Drive and duplicate downloads

After upgrading, reload the extension from the installed folder and check that automatic handoff is enabled. Start a download using Drive's **Download** button. For eligible direct files, VeloGet opens **Download File Info** even when automatic start is enabled. If the file is already listed or saved, choose **Skip** or explicitly allow another copy.

For a restricted file, **Connect Google Drive** asks for permission on the Google Drive download host once. This connection is optional. Chrome authenticates the request using your existing session. VeloGet receives the file in chunks and saves it after you choose **Start Download**. The connection does not send cookies to the desktop app. Keep the transfer tab open until it finishes. Your next supported private file uses that permission automatically.

This option requires an HTTPS download link on `drive.usercontent.google.com`, an active Google session and a file up to 8 GiB. If interrupted, start a fresh download in Drive. A one-time POST, a browser-only blob or a Google security warning may still prevent transfer. The separate general cookie forwarding option is unnecessary for this connection and remains off by default.

## Video & subtitle picker

1. Open a video page and choose **Enable video picker** in the VeloGet popup. Approve the browser's permission request for that site.
2. Start playback. Open **↓ Download video** at the top of the player and select a video rendition or subtitle track (`.vtt`, `.srt`, `.ass`, `.ssa`) to send to VeloGet. The menu shows the format, quality/language, and file size where available. HLS size estimates are marked as estimated.
3. Use **Disable video picker** in the popup to turn it off for that site. The picker remembers enabled sites across visits.

The picker supports direct video files, finite unencrypted MPEG-TS & fMP4 HLS playlists, `blob:`-backed HTML5 players, and `<track>` subtitle streams. Encrypted DRM streams stay in the browser.

## Google Chrome (Recommended Setup)

1. Open **`chrome://extensions`** in Google Chrome.
2. Turn ON **Developer mode** in the top-right corner.
3. Click **Load unpacked** and select the **`Browser Extensions\Chromium`** folder inside your VeloGet install folder (typically `%LOCALAPPDATA%\Programs\VeloGet\Browser Extensions\Chromium`), or select `browser-extension` if running from source.
4. Pin **VeloGet** to Chrome's toolbar. Open **Menu → Setup guide** in the desktop app, then open the extension popup. The guide permits one new pairing for up to five minutes. Reopen the guide to pair another browser.
5. Keep VeloGet running with its browser bridge enabled. Eligible downloads go strictly to VeloGet, and cancelling in VeloGet cancels completely without falling back to Chrome.

## Other Chromium Browsers (Edge, Brave, Vivaldi, Opera)

Follow the same steps using `edge://extensions`, `brave://extensions`, `vivaldi://extensions`, or `opera://extensions` and select `Browser Extensions\Chromium`.

## Firefox

1. In desktop Firefox 140 or later, open `about:debugging#/runtime/this-firefox`.
2. Choose **Load Temporary Add-on…** and select `manifest.json` inside `Browser Extensions\Firefox`.
3. Open the desktop **Setup guide** and then the extension popup. You can also paste the pairing token under **Advanced connection**.

## Which downloads hand off

Automatic handoff captures non-private HTTP(S) downloads—including redirects, signed query URLs, unknown-size chunked streams, disk images (`.iso`, `.img`, `.dmg`, `.vhd`), subtitles (`.srt`, `.vtt`, `.ass`), archives, documents, media, and installers—while blocking web pages and unsafe script traps (`.html`, `.js`, `.bat`, `.ps1`, `.vbs`, `.lnk`). Disk images and installers always ask for confirmation in VeloGet's **Download File Info** window.

If a site requires login cookies (e.g., private trackers, gated mirrors, or Cloudflare), you can opt in to **Forward browser cookies for logged-in downloads (RAM-only)** in **Desktop connection & capture rules**; cookies are kept strictly in RAM for the active transfer and never written to disk.

Use **Capture all non-webpage downloads**, custom extension filters, site/URL exclusions, **Recent browser activity**, or `Alt+Shift+Y` (**Keep next link in browser**) to fine-tune capture behavior.
## BitTorrent in VeloGet 3.0

Right-click a magnet link or select its complete text and choose **Download with VeloGet**. The desktop app opens an offline review. Fetching metadata contacts peers, then you can choose files before downloading. Captured `.torrent` files open for review after the file transfer completes. To route normal magnet clicks, choose VeloGet for MAGNET in Windows Default apps.
