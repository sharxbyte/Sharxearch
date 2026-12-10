# Guide

## How it fits together

```
 browser on this PC ──────────────► 127.0.0.1:38471 ─┐
 phone / other devices ─ Tailscale ─► :8443 or :38473 ┴► front door (wake agent, on Windows)
                                                          │ starts the VM when needed, works out who is asking
                                                          ▼
                              127.0.0.1:38510  search server (FastAPI, in the WSL distro "sharxearch")
                                 ├─ SearXNG, direct (:38520) and through the VPN (:38522)
                                 ├─ SQLite: suggestions, hashed votes, encrypted saved answers
                                 └─ LM Studio on Windows (127.0.0.1:1234), optional
```

- **Wake agent:** a logon task that runs as you, without admin rights. It stops the VM after 30 idle minutes.
- **Who is asking:** identified with `tailscale whois`.
  - *Owner* is your own devices: shared history, My PC tab.
  - *Member* is another user in your tailnet: their own history.
  - *Guest* is a device shared in from someone else's tailnet: their own history, VPN always on. Guests can't search until a
    VPN config is installed.
- **File Optimizer:** answers on `127.0.0.1` only. It is never served to other devices.

| Port | Service | Reachable from |
|---|---|---|
| 38470 | Wake agent (signed requests only) | this PC, tailnet |
| 38471 | Search page | this PC |
| 38472 | File Optimizer | this PC |
| 38473 | Search page on the Tailscale address | tailnet |
| 8443 | Search page over HTTPS (`tailscale serve`) | tailnet |
| 53 | DNS cache on the Tailscale address (optional) | tailnet |
| 38510, 38520–38522 | Search server, SearXNG, VPN proxy | this PC |
| 3390 | VM desktop (optional) | this PC |

## Settings

Agent settings are in `%LOCALAPPDATA%\Sharxearch\agent.json`. Restart the "Sharxearch Wake Agent" task after a change.

| Setting | Default | What it does |
|---|---|---|
| `idle_shutdown_minutes` | 30 | Stop the VM after this long without a search |
| `pc_search` | set by the installer | My PC tab and File Optimizer |
| `pc_index_hours` | 6 | Hours between scans for changed files |
| `pc_model` | empty | AI model for file questions and the optimizer. Empty uses the first one LM Studio lists |
| `bind_tailscale`, `front_ip_port`, `dns_port` | set by the installer | Access from your tailnet. 0 turns a port off |
| `start_lmstudio` | true | Start LM Studio's server when the VM wakes |
| `lmstudio_logs_off` | set by the installer | Turn off LM Studio's request logging and delete its server logs |
| `allowed_tailscale_nodes` | empty | Only these devices may use the wake port |

Search server settings are in `/etc/sharxearch/orchestrator.env` inside the VM. Restart `sharxearch-orchestrator` after a
change.

| Variable | Default |
|---|---|
| `SHARXEARCH_EXPAND_MODEL` | `qwen/qwen3-4b-2507`: reads questions, broadens searches, checks pages, short answers, word problems |
| `SHARXEARCH_ANSWER_MODEL` | same as above; a different model here makes LM Studio swap models, which is slow |
| `SHARXEARCH_ASSIST_MODEL` | `qwen/qwen3-vl-8b`: chat, result filtering, reading images |
| `SHARXEARCH_EXPAND_TTL`, `SHARXEARCH_ASSIST_TTL` | 1800 and 300: seconds before an idle model is unloaded |
| `SHARXEARCH_EBAY_CLIENT_ID`, `SHARXEARCH_EBAY_CLIENT_SECRET` | set by `set-ebay-keys.ps1` |

Some models refuse ordinary search words (medical, legal, security). If searches aren't broadened when you expect it, try a
less restrictive small model.

**File index:** `pcindex.json` in the index folder.
- `exclude`: folders to skip.
- `unknown_ext`: `"skip"` leaves out files with unrecognised extensions.

**File Optimizer:** `optimizer.json` beside it.
- `protect`: paths never to touch, for example `["\\my game"]` for a game you keep installed twice.
- `redundancy`: how many copies to keep on separate disks.

## How results are checked

1. The top 30 results' pages are read at the same time, for 3.5 seconds at most.
2. Left out: dead pages, questions with no replies, and pages missing most of your words. **Show** lists them with the
   reason. Results you gave a thumbs-up are never left out.
3. If the small model is loaded, it also reads the excerpts and moves pages that contain an answer up. If it's slow because
   the graphics card is busy, searches carry on without it for 3 minutes.

Some sites (Reddit, Quora, Wikipedia and others) don't allow automated reading. They are judged by their preview text.

A **short answer** needs:
- two agreeing sites, at least one of them an expert, news or reference source (or three sites that aren't mostly forums);
- quotes that really are on those pages, and every figure in at least two of them;
- no reliable source against it;
- a separate final check that it answers the question.

Opinions and "best …" searches never get one. AI can still be wrong, so the sources are always linked.

## Privacy details

- Votes and saved answers are keyed by HMAC, with the key in a separate file. Saved answers are encrypted under a key made
  from the search itself, so they can only be opened by running the same search again.
- Page text read during checking stays in memory for up to 15 minutes. It isn't written to disk.
- The DNS cache stores names the same way and logs nothing.
- The file index is readable only by your account, SYSTEM and Administrators.

## Updating and changing

- Run the installer again to update, add or remove parts. Settings and data are kept.
- After changing anything in `server/`, run `.\host\setup\deploy-server.ps1`.
- Tests: `python -m unittest discover -s tests` in `server/orchestrator`, `python -m unittest test_agent` in
  `host/wake-agent`, and `python tests\run_tests.py` for the file tools. The last one creates small test folders on your
  drives and removes them again.

## If something doesn't work

| Problem | Try |
|---|---|
| "Starting" never ends | `wsl -d sharxearch -u root -- systemctl status sharxearch-orchestrator sharxearch-searxng` |
| Page on 38471 doesn't open at all | Start the "Sharxearch Wake Agent" task in Task Scheduler; the log is `%LOCALAPPDATA%\Sharxearch\logs\agent.log` |
| The VM runs but Windows can't reach it | Mirrored networking isn't active yet: run `wsl --shutdown`, then search again |
| Few or no results through the VPN | Some engines block VPN addresses. Try another server from your provider |
| VPN check | `wsl -d sharxearch -u root -- sh /opt/sharxearch/vpn/sharxearch-vpn-check.sh` shows both addresses; they should differ |
| A full-tunnel VPN app on Windows | It can block the DNS cache and the VM's own traffic. Use the per-search VPN instead, or split tunneling |
