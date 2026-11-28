# swiftbar-token-usage

**Your Claude and Codex usage limits, always visible in the macOS menu bar.**

A small [SwiftBar](https://github.com/swiftbar/SwiftBar) plugin. It shows how much of each usage window you have used, so you can see a limit coming before you hit it. Open the menu for every window and its reset time. It is a single Python file with no dependencies beyond the standard library.

<p align="center">
  <img src="docs/assets/showcase.gif" width="580" alt="The macOS menu bar shows orange Claude bars and a purple Codex bar, each with its percentage drawn over it. Opening the menu lists every usage window with a bar, the percentage used and the reset time. The menu refreshes, the title updates, and reopening the menu shows the new reading.">
</p>
<p align="center"><sub>Rendered from the plugin's own title images and menu output, using sample data. The values are illustrative.</sub></p>

## Highlights

- **Always-visible bars.** Claude's 5-hour and weekly windows appear in orange and Codex's current window in purple. Each bar has its percentage drawn over it.
- **Every window in the menu.** Opening the menu shows each window the service reports, including model-scoped weekly limits, with a bar, the percentage used and a reset countdown.
- **Early warnings.** A window's reset line turns orange at 75% and red at 90%.
- **Fast and polite.** The menu draws from a local cache and never waits on the network. Claude is asked for usage at most once every 5 minutes.
- **Light and dark menu bars.** The title is drawn for both and switches when the appearance changes.
- **Read-only.** The plugin reads your existing Claude Code and Codex CLI logins. It never changes, refreshes or stores them.
- **Nothing to install but the file.** It runs on the system `/usr/bin/python3` (3.9) and newer, on stock SwiftBar 2.1.1.

## At a glance

<p align="center">
  <img src="docs/assets/title-states.gif" width="600" alt="The menu-bar title on light and dark menu bars, magnified two times, across a sample day: low usage in the morning, a filling 5-hour window, a window near its limit, a dash right after the window resets, a fresh low reading, and a star marking a stale reading.">
</p>
<p align="center"><sub>The title on light and dark menu bars across a sample day, magnified 2×. The values are illustrative.</sub></p>

| You see | It means |
| --- | --- |
| `C 5h` · `wk` | Claude's 5-hour and weekly windows, in orange. |
| `Cx wk` | Codex's tightest window (`5h`, `wk`, `30d`, …), in purple. |
| Filled cells | The share used. Each of the 10 cells is 10%. Only 0% is empty and only 100% is full. |
| `…` | Waiting for the first reading. |
| `–` | The latest reading has no current value for this window, for example just after it reset. |
| `*` after a provider | That provider's reading is stale: more than 15 minutes old, from the Codex session log, or kept after a failed refresh. |
| A provider is missing | It is unavailable and has no reading yet, for example because its CLI is missing or you are signed out. The menu says why. |
| `Token usage !` | Every provider is unavailable. Open the menu to see why. |

## Requirements

- macOS with [SwiftBar](https://github.com/swiftbar/SwiftBar) 2.x.
- For Claude: [Claude Code](https://code.claude.com), signed in with a Claude.ai Pro, Max or Ultra plan. Claude Code keeps its login in the Keychain item `Claude Code-credentials`.
- For Codex: the [Codex CLI](https://github.com/openai/codex) (`codex`), signed in with ChatGPT. The plugin looks for it on `PATH` and in `~/.local/bin`, `/opt/homebrew/bin` and `/usr/local/bin`.

You can use just one of the two. A provider that isn't set up is left out of the menu-bar title, and the menu says what it needs.

## Install

1. **Add the plugin to SwiftBar.** Clone or download this repository, then symlink or copy `swiftbar-token-usage.5m.py` into your SwiftBar plugin folder. From the repository folder:

   ```sh
   ln -s "$PWD/swiftbar-token-usage.5m.py" "$(defaults read com.ameba.SwiftBar PluginDirectory)/swiftbar-token-usage.5m.py"
   ```

   If you copy the file instead, keep it executable (`chmod +x swiftbar-token-usage.5m.py`).

2. **Refresh SwiftBar.** The title shows `…` until the first reading arrives, usually within a few seconds.

3. **Allow Keychain access when asked.** On the first Claude reading, macOS may ask whether `security` may access `Claude Code-credentials`. Choose **Always Allow** to avoid repeat prompts. Claude Code rotates that item, so the prompt can come back after it signs in again. If you deny access, the menu shows a Keychain message and the plugin waits an hour before it asks again. **Refresh now** retries sooner.

## Everyday use

- **Glance at the title** to see how close you are to each limit.
- **Open the menu** for the full picture. Each provider lists every window it reports, with:
  - a 20-cell bar (`█` used, `░` left), so it reads without color;
  - the percentage used;
  - the reset countdown and the reset time, which turn orange at 75% and red at 90%;
  - when the reading was taken, and whether it is stale.
- **Refresh now** fetches a new reading straight away. SwiftBar also refreshes the plugin every 5 minutes (the `5m` in the filename) and whenever you open the menu.
- **Open Claude usage page** and **Open Codex usage page** go to [claude.ai/settings/usage](https://claude.ai/settings/usage) and [chatgpt.com/settings/usage](https://chatgpt.com/settings/usage?tab=overview).

The windows come from what each service reports and are never hard-coded:

- **Claude:** the 5-hour session, the weekly limit for all models, and model-scoped weekly limits, for example `seven_day_opus` or a Fable weekly limit on Max.
- **Codex:** every window of every bucket in `rateLimitsByLimitId`, falling back to `rateLimits`. Labels come from the window length (300 min → `5h`, 10080 → `wk`, 43200 → `30d`, …). The title uses the tightest window of the main `codex` bucket, or of any bucket when that one is missing.

If the menu-bar image can't be drawn, the title falls back to text, with the same `*` stale marker:

```
C 5h 36% · Cx wk 31%
```

## Where the numbers come from

**The menu never waits on the network.** Each SwiftBar run draws instantly from the local cache. When a reading is due, it starts a background worker (`swiftbar-token-usage.5m.py --fetch`). When the worker finishes, it asks SwiftBar to redraw through `swiftbar://refreshplugin`. A lock file keeps workers from overlapping.

**Codex** comes from the Codex CLI itself. The plugin runs `codex -s read-only -a never app-server` and sends only two requests: `initialize` and `account/rateLimits/read`. It stops the CLI after 20 seconds. The Codex CLI handles its own login, and the plugin never touches `~/.codex/auth.json`. If the live read fails, the menu shows the newest `rate_limits` entry from your local Codex session logs (`~/.codex/sessions`), marked stale with its age.

**Claude** comes from `GET https://api.anthropic.com/api/oauth/usage`, the endpoint behind Claude Code's own `/usage`. It uses the OAuth token that Claude Code keeps in the Keychain.

> [!NOTE]
> This Claude endpoint is undocumented. It could change or stop working without notice. If it does, the menu keeps showing the last good reading, marked stale, together with the error.

To stay gentle on that endpoint, the plugin:

- makes **at most one request every 5 minutes**, manual refreshes included;
- honors `Retry-After` on HTTP 429, waiting at least 5 minutes. Without that header, it backs off from 10 minutes, doubling up to an hour;
- shows "Open Claude Code to sign in again" on HTTP 401/403 or an expired token. It never refreshes the token itself, because Claude Code owns rotation.

## Privacy and security

- **Your Claude token stays secret.** It is read from the Keychain read-only (`security find-generic-password -w`) and reaches the plugin only through the `security` output pipe. It is never printed, logged, cached, written, refreshed or put in process arguments. It is sent only in the request header, and HTTP redirects are refused, so it can't be forwarded elsewhere.
- **Only usage numbers are cached.** They live in `~/Library/Caches/swiftbar-token-usage/` with owner-only permissions (`0700` folder, `0600` files). The title image cache, `title.json`, holds only the latest image and a hash of the numbers it shows. A cached title that doesn't look like a valid `image=` line is ignored and redrawn.
- **It only reads.** The Codex app-server also offers methods that change state, such as consuming reset credits or logging out. The plugin never calls them.
- **No telemetry.** The only network request the plugin makes itself is the Claude usage request above. Codex is queried through your own Codex CLI.

## Troubleshooting

| Symptom | What to do |
| --- | --- |
| The title shows `…` for a long time | Run `./swiftbar-token-usage.5m.py --fetch` and then `./swiftbar-token-usage.5m.py` in a terminal, and read the menu output it prints. |
| Claude is missing, or the menu says "No Claude Code login" | Run `claude` and sign in with a Claude.ai plan. |
| "Keychain access denied or unavailable" | Click **Refresh now** and choose **Always Allow** when macOS asks. |
| "Open Claude Code to sign in again" | Open Claude Code and sign in if it asks. The plugin picks up the new login on its next reading. |
| "rate-limited (HTTP 429)" | Nothing to do. The plugin waits as asked and keeps showing the last reading. |
| Codex is missing, or "codex CLI not found" | Install the Codex CLI and sign in. If it lives elsewhere, set `SWIFTBAR_TOKEN_USAGE_CODEX_BIN` to its path in the environment SwiftBar gives plugins. |
| A `*` appears next to a provider | The reading is stale. The menu shows its age and the error, if any. It clears on the next good reading. |
| `Token usage !` | No provider is available. Open the menu to see each one's error. |

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `SWIFTBAR_TOKEN_USAGE_CODEX_BIN` | found on `PATH` | Path to the `codex` executable. |
| `SWIFTBAR_TOKEN_USAGE_CACHE_DIR` | `~/Library/Caches/swiftbar-token-usage` | Where usage readings and the title image are cached. |

## Development

The tests use only the standard library and also pass on `/usr/bin/python3` (3.9):

```sh
python3 -m unittest discover -s tests
```

They use synthetic fixtures in `tests/fixtures/` and a fake app-server in `tests/fake_codex.py`. They make no network or Keychain calls; both are patched to fail if touched.

To try a live fetch from a terminal without SwiftBar:

```sh
./swiftbar-token-usage.5m.py --fetch                    # add --provider codex or --provider claude for one
./swiftbar-token-usage.5m.py                            # print what SwiftBar would show
```

### Showcase GIFs

`docs/tools/render_showcase.py` regenerates the GIFs in `docs/assets/`. It feeds deterministic sample readings through the plugin's own parsers, title drawing and menu output, then draws the desktop, menu bar and menu around them in HTML. Headless Google Chrome takes the screenshots and ImageMagick 7 (`magick`) assembles the GIFs. These tools are needed only to rebuild the images, not to run the plugin. The script touches no network, Keychain, Codex CLI or usage cache.

```sh
python3 docs/tools/render_showcase.py
```

## License

[MIT](LICENSE) © 2026 Feifan Qiao
