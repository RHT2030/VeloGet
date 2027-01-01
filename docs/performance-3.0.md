# VeloGet 3.0 performance and feature comparison

VeloGet 3.0 reduced the time to display and filter long histories. The most noticeable transfer gain in this test was on batches of small files. Speed depends on the server, network, disk, peer availability and machine load.

## Desktop on Windows 11 x64

The benchmark creates an isolated queue, loads synthetic completed records, shows a Qt window offscreen, and interacts with the full list. The table covers 10,000 records. Each cell shows both runs in order. The second pair ran 3.0 first. Opening includes window construction and the first event processing pass. Timed operations report the median within each run. Memory is the resident process size after opening.

| Operation | 2.0.5 | 3.0.0 |
| --- | ---: | ---: |
| Open history | 4.38 / 6.26 s | 0.24 / 0.20 s |
| Filter to one result and clear | 4.94 / 5.67 s | 0.16 / 0.21 s |
| Refresh visible queue | 88.7 / 105.7 ms | 19.6 / 21.1 ms |
| Refresh hidden queue | 18.6 / 17.6 ms | 7.0 / 4.0 ms |
| Repeated duplicate lookup | 299 / 259 ms | 8.4 / 15.2 ms |
| Save to disk | 595 / 512 ms | 734 / 230 ms |
| Resident memory | 186 / 185 MiB | 99 / 99 MiB |

The renderer creates cells for the visible area plus a margin. Scrolling, search and selection still operate on every row. Repeated duplicate reviews reuse the index of parsed URLs, with invalidation for edited, renamed, removed or cancelled jobs. Full saves varied considerably across runs. One was slower in 3.0. There is no consistent save-time gain to claim here.

## Direct downloads

The baseline was VeloGet 2.0.5 at commit `5dea676`. Both versions used the same loopback server, generated content, connection limits and Windows machine. The transfer harness ran CPython 3.13.5, each trial in a fresh process. Wall time includes the independent SHA-256 comparison and file cleanup. CPU time and peak resident memory cover the client. Each row below is one paired observation. Large-file trials overlapped other tests on this PC. These numbers describe these workloads only. Small differences, especially in subsecond tests, need repeated measurement.

| Workload | 2.0.5 time | 3.0.0 time | Peak MiB, old → new | CPU seconds, old → new |
| --- | ---: | ---: | ---: | ---: |
| HTTP 1 GiB, 1 connection | 43.147 s | 41.490 s | 41.1 → 36.9 | 24.88 → 24.94 |
| HTTP 1 GiB, 8 connections | 41.813 s | 33.209 s | 85.0 → 57.2 | 27.81 → 28.61 |
| HTTP 10 GiB, 1 connection | 346.099 s | 347.353 s | 41.2 → 36.7 | 153.48 → 146.94 |
| 80 × 64 KiB, sequential | 32.906 s | 16.597 s | 51.0 → 51.1 | 17.83 → 11.48 |
| 80 × 64 KiB, 4 at a time | 17.530 s | 12.034 s | 53.3 → 54.2 | 12.97 → 11.86 |
| Paced HTTP 32 MiB, 1 connection | 4.641 s | 4.066 s | 39.4 → 36.4 | 0.83 → 1.08 |
| Paced HTTP 32 MiB, 8 connections | 1.327 s | 1.219 s | 61.2 → 49.6 | 1.39 → 1.25 |
| HLS 64 segments, 1 connection | 2.581 s | 2.399 s | 59.2 → 58.7 | 0.95 → 1.00 |
| HLS 64 segments, 8 connections | 1.985 s | 1.804 s | 58.9 → 58.7 | 0.86 → 0.91 |
| FTP 64 MiB | 0.491 s | 0.396 s | 34.3 → 35.5 | 0.38 → 0.38 |

All 336 file comparisons across these trials matched. The eight-connection 1 GiB test used about 33% less peak memory, with slightly more client CPU time. The small sequential workload finished in roughly half the time. The paced single-connection test used an extra quarter second of CPU. FTP and parallel small files used slightly more memory. The source-level changes include smaller per-range file buffers, sizing worker pools to available work and grouping reads when data is already available.

The first 10 GiB baseline attempt exceeded the harness's 300-second timeout. With a 900-second limit, both versions finished and returned the same checksum. The newer version took 1.25 seconds longer (0.36%) and used about 11% less peak memory. Treat the speed difference as inconclusive. A final adjustment to worker sizing for resumed partial files was made after the fresh-file trials began. These measurements do not quantify resume performance.

## BitTorrent and browser validation

A local seed serves generated files to native libtorrent 2.1.3. The tests check selected-file downloads, skipped files, recovery while paused, magnet metadata retrieval before payload consent, full payload bytes and safe removal. The fixture disables public discovery and filters non-loopback connections. It measures correctness independently of live public swarm conditions.

Browser tests cover takeover, duplicate prompts, unsupported sources, session-bound Drive transfers and magnet review. The Drive test uses a simulated authenticated response. It cannot establish behavior for every Google account or policy. Windows and browser security checks can prevent takeover. No user profile or private Drive content is included in the benchmarks.

One test click immediately after loading an unpacked extension in a new Chrome profile completed in Chrome without a desktop prompt. The test had not verified the bridge connection before clicking. After installation or a reload, wait for the extension to show that it is connected. The confirmed-connection test checks that the first 8 MiB file matches, the second click prompts for a duplicate and Chrome keeps no copy.

## How VeloGet compares

| Area | VeloGet 3.0 | [Prism](https://prismdl.site/) |
| --- | --- | --- |
| Platforms | Windows 10/11 x64 | Windows, macOS and Linux |
| Transfers | HTTP/1.1, HTTPS, FTP, HLS, up to 32 connections, adaptive splitting | Advertises up to 32 connections, HTTP/2, FTP/FTPS, HLS and DASH |
| BitTorrent | Local .torrent files and magnets, file priorities, explicit metadata review, optional seeding, recheck and recovery | Advertises .torrent files and magnets |
| Browser workflow | Chromium and Firefox extensions, duplicate review, signed-in Drive relay, per-site controls | Browser integration and media detection |
| Extra tools | Recurring queues, offline website capture, duplicate content review, optional antivirus for direct transfers | Cross-device Prism Send and compact mode |

Prism offers broader platform and protocol coverage. VeloGet focuses on Windows queue management and explicit review of downloads. The Prism column uses published features. No head-to-head speed trial was run, so the figures above cannot rank the two apps. For further comparison, [Free Download Manager](https://www.freedownloadmanager.org/features.htm) combines torrents with cross-platform support, [Internet Download Manager](https://www.internetdownloadmanager.com/features2.html) emphasizes browser integration and dynamic segmentation, and [qBittorrent](https://www.qbittorrent.org/) offers a dedicated torrent workflow. VeloGet uses [libtorrent](https://www.libtorrent.org/features.html) for peer transfers.

## Reproduce the comparison

In a fresh checkout with the development dependencies installed, run the following PowerShell commands. The 10 GiB trial requires more than 10 GiB of free scratch space. Use multiple repetitions and a quiet machine for timing decisions. The measurement dependency psutil is optional for the application.

```powershell
python -m pip install psutil
New-Item -ItemType Directory -Force build/speed300/baseline
git archive --format=zip 5dea676 -o build/base300.zip
Expand-Archive build/base300.zip build/baseline300
Copy-Item build/baseline300/transfer.py,build/baseline300/hls.py build/speed300/baseline/
$env:QT_QPA_PLATFORM = 'offscreen'
python tools/benchmark_app.py --root build/baseline300 --output build/old.json
python tools/benchmark_app.py --output build/new.json
python tools/benchmark_transfers.py --large-gib 1 --repeat 1 --output paired.json
python tools/benchmark_transfers.py --large-gib 10 --only 10GiB-1conn --output large.json
python -m unittest -v test_desktop300 test_speed300 test_torrent_engine
```
