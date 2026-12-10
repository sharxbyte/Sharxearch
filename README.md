<p align="center"><img src="docs/logo.png" width="140" alt=""></p>

# Sharxearch

A private search engine hosted on your own Windows PC. Apart from relying on the scraping of other search engines and listing the results, it searches independently and filters results from SEO spam pages. and keeps no logs of what you searched for. It can also search the files on your PC, and sharxearch file manager can help clean up disk space, find redundant files, unused files, or just help you locate files across multiple disks, frequently faster and more accurately than windows search. it hosts an independent index of your files, can sort and group them intelligently, and can even allow remote access to your files from your other devices over your own private network.

These were programmed using Visual Studio Code, with the assistance of Claude Code.

## What it does

- **Search tabs:** All, Images, Videos, News, Research, Files, Shopping and Chat, plus My PC for your own files.
- **Checks pages first:** reviews the top 30 results for relevence before listing them. It leaves out dead pages, off-topic pages and
- **Short answers:** one line, "Sources suggest …", with the sources linked. It appears only when independent sources agree
  and a second check passes. Otherwise you just get the results.
- **VPN per search:** one switch sends searches through your VPN provider (any WireGuard config). If the tunnel is down, the
  search fails; it never falls back to your own connection.
- **locally hosted agent learns based on your feedback and will adjust future searches based on your up and downvotes
- **Runs only while in use:** the search server lives in a small virtual machine that starts when someone searches and stops
  after 30 idle minutes.

Optional parts, chosen during install:

| Part | What you get |
|---|---|
| **PC files** | Search the names and contents of your files, ask questions about them, and the File Optimizer: duplicates, large files, backups, broken files, installers and updates, old Windows folders. Changes can be undone. |
| **Tailscale** | Use the same search page from your phone and other devices. Only devices in your [Tailscale](https://tailscale.com) network can reach it. People you share it with get their own history and always search through the VPN. |
| **DNS cache** | Encrypted, caching DNS for your Tailscale devices. |
| **Remote wake** | A phone app and widget that start TeamViewer on your PC. |
| **VM desktop** | A KDE desktop inside the virtual machine, opened with Remote Desktop. |
| **Browser** | Build scripts for a hardened Chromium, based on ungoogled-chromium. Not part of the installer. |

## Install

You need Windows 11 (22H2 or newer), virtualization turned on in the BIOS, and about 5 GB of space.
Open PowerShell (no need to run it as administrator) and paste:

```powershell
irm https://raw.githubusercontent.com/sharxbyte/Sharxearch/main/install.ps1 | iex
```

It asks its questions first, then shows at most one admin prompt. If Windows has to turn on WSL, restart and run the same
command again; your answers are saved.

```powershell
# from a clone: show every change without making it
powershell -ExecutionPolicy Bypass -File .\install.ps1 -WhatIf

# no questions
powershell -ExecutionPolicy Bypass -File .\install.ps1 -Yes -Parts PcTools,Tailscale -VmDir D:\Sharxearch\vm -IndexDir D:\Sharxearch\index

# remove (add -DeleteData to delete settings and the file index too)
powershell -ExecutionPolicy Bypass -File .\install.ps1 -Uninstall
```

Then open **http://127.0.0.1:38471/**, or use the Sharxearch shortcut. To search from the address bar, add it as a search
engine in your browser with `http://127.0.0.1:38471/?q=%s`.

**Good to know before installing:** the installer changes WSL settings that apply to all your distros (mirrored networking,
and stopping WSL when idle). Your old `.wslconfig` is kept as `.wslconfig.before-sharxearch`. With PC files on, your drives
are rescanned every 6 hours at low priority.

## After installing

- **VPN:** download a WireGuard config from your provider, then run
  `.\host\setup\install-vpn-config.ps1 -Path .\wireguard.conf`. Without one, searches go out on your own connection.
  If you add it later, turn **Search through VPN** on once on the search page.
- **AI:** install [LM Studio](https://lmstudio.ai) and download `qwen/qwen3-4b-2507` (about 2.5 GB) and `qwen/qwen3-vl-8b`
  (about 6 GB). The small one handles short answers, word problems and broader searches. The larger one handles chat and
  images. Use other models with `.\host\setup\set-models.ps1`. Everything else works without AI.
- **eBay prices and shipping in Shopping:** run `.\host\setup\set-ebay-keys.ps1` with a free eBay developer key.
- **Phone app:** see [clients/android/wakeremote](clients/android/wakeremote/README.md).

All settings, ports and the design are in [docs/GUIDE.md](docs/GUIDE.md).

## Privacy

- Searches go to public search engines (through [SearXNG](https://github.com/searxng/searxng)), from your VPN's address if
  you use one, otherwise from yours. Sites whose pages are checked see that same address, even if you never open them.
- No request logs. Votes and saved answers are stored hashed or encrypted, so they can't be read back as a history.
- Your recent searches are kept in plain text, only for suggestions. **Clear my history** deletes them.
- AI runs on your PC. Nothing is sent to an AI service.
- The virtual machine can't see your Windows drives or start Windows programs.

## License

[GPL-3.0](LICENSE)
