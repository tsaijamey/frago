[简体中文](browser-support.zh-CN.md) · [README](../README.md)

# Browser Support: Two-Track Hand-Eye Coordination

frago gives an agent two ways to see and act on a screen. Each track has a clear job, and the default track is the signed-in browser extension bridge.

| Track | Entry | Runs on | Best for |
|---|---|---|---|
| **A: Signed-in browser** | `frago browser` | The user's own browser profile through an extension bridge | Logged-in sites, scraping, form work, daily page operations |
| **B: Virtual desktop stage** | `frago desktop` | A scriptable stage with a headless Chrome for Testing actor and camera | Recorded demos, narrated videos, slides, multi-window scenes |

Track A drives a browser the user already uses. Track B drives a stage that exists only for the agent. Both share one rule: the agent never launches a raw browser process by itself.

## Track A: Signed-In Browser

Track A is the default path for every page operation. An extension and a native-messaging bridge connect the CLI to a Chromium-based browser running the browser's own profile.

```bash
# Start the browser and the extension bridge
frago browser start

# Check bridge health and available browsers
frago browser status
frago browser check

# Tear down browser, daemon, and socket
frago browser stop
```

`frago browser start` runs the whole chain: fetch Chrome for Testing when the machine has none, pick a browser, launch the native-messaging daemon, write the extension manifest, launch the browser with the extension loaded, and wait for the bridge handshake.

### Supported Browsers

| Browser | Support | Notes |
|---|---|---|
| Chrome for Testing | Default | frago downloads it to `~/.frago/tools/chrome-for-testing/` on demand |
| Edge | Yes | Stable, then Beta, then Dev |
| Chromium | Yes | Open-source base |
| Chrome (Beta, Dev, Canary) | Yes | Chrome Stable is excluded; it ignores `--load-extension` since v137 |
| Brave, Vivaldi | Yes | Detected in the same picker order |
| Firefox | No | CDP support was removed in Firefox 141 |
| Safari | No | No CDP support |

The picker takes the first available browser in this fixed order: Chrome for Testing → Edge Stable → Edge Beta → Edge Dev → Chromium → Chrome Beta → Chrome Dev → Chrome Canary → Brave → Vivaldi. Chrome for Testing comes first because it is never the browser a person uses for daily work.

Chrome for Testing has no vendor profile, so frago keeps its profile at `~/.frago/profiles/cft/extension/`. Every other browser uses its own default profile: logins, cookies, and saved passwords are visible to the agent, and agent logins are visible to the user. One browser instance per profile; if `start` hits a live lock, it asks you to `stop` first.

### Tab Groups

A group is a native browser tab group with a name on the tab strip. Every agent page lands in its own group, so concurrent agents never touch each other's tabs and the user can tell whose pages are open.

| Rule | Behavior |
|---|---|
| Five tabs per group | A sixth tab fails and lists the five current tabs |
| `navigate` replaces | Replaces the group's current tab, not the tab on screen |
| `--new` opens | The only way to add a tab to a group |
| `group-close` when done | A group with no activity for 30 minutes closes itself |

```bash
frago browser navigate https://example.com --group research
frago browser navigate https://example.com/b --group research --new
frago browser groups
frago browser group-info research
frago browser group-close research
frago browser group-cleanup
frago browser reset
```

Every tab command takes `--group <name>`, or falls back to `FRAGO_CURRENT_RUN` inside a recipe run. Management commands (`groups`, `group-info`, `group-close`, `group-cleanup`, `reset`, `status`, `check`, `detect`) need no group.

`reset` closes every tab except the landing page. Inside a recipe run with `FRAGO_CURRENT_RUN` set, it closes only the current group. `group-cleanup` removes groups whose tabs no longer exist.

### Background Operations and Focus

Track A works in the background. Opening, navigating, clicking, and extracting leave the user's visible tab and window focus alone. This is the main reason it is the default.

Some pages only render content while their tab is active. Scroll on such a page returns `scrolled: 0` with a hint instead of moving the user's screen. Pass `--activate` to make the group's tab the current tab in its own window:

```bash
# Scroll in the background by default
frago browser scroll --group research 800

# Bring the tab to the front of its own window, then scroll
frago browser scroll --group research 800 --activate
frago browser scroll-to --group research "#footer" --activate
```

`scroll --activate` and `scroll-to --activate` do not move window or application focus. `switch-tab --activate` is different: it brings the tab and its window to the front on purpose. Use it only when a person should see the page.

A minimized window still reports its pages as hidden. Content already rendered scrolls, but new content stops loading, and `--activate` does not help. The hint tells the caller to restore the window.

### Extension Side Panel

The bridge extension is a Manifest V3 extension. Its manifest declares `side_panel.default_path` as `sidepanel/index.html`, so the browser shows the session context panel in its built-in Side Panel. The panel sits beside the page and shows the session context for the current group. It does not open a separate window and does not change tab focus.

### Page Operations

```bash
frago browser get-content --group research
frago browser get-content --group research "#main-content"
frago browser get-title --group research
frago browser click --group research "#submit"
frago browser click --group research "button[type=submit]" --wait-timeout 15
frago browser exec-js --group research "document.title" --return-value
frago browser wait --group research 2
frago browser zoom --group research 1.2
frago browser screenshot --group research output.png
```

`get-content` takes its selector as a positional argument; there is no `--selector` flag on it. `click` uses JavaScript first and falls back to a coordinate click; `--precise` forces the coordinate path.

Backend differences on page operations:

| Option | Extension backend (default) | CDP backend |
|---|---|---|
| `navigate --wait-for` | Dropped; poll with `exec-js` | Supported |
| `screenshot --full-page` | Ignored; captures the viewport | Supported |
| `screenshot --quality` | Ignored; PNG output | Supported |
| `underline` | Positional `selector` only | Positional `selector` or `--text` |

`underline` on the extension backend accepts only a positional CSS `selector`. Text matching (`--text`) is available on the CDP backend only. Use `highlight`, `pointer`, `spotlight`, `annotate`, or `underline` to verify selectors, then `clear-effects` to remove them.

### Anti-Bot Probe

The extension backend runs inside a signed-in browser environment, so Cloudflare, Datadome, Akamai, and similar checks usually pass without extra flags. Probe a group's current page before retrying a blocked page:

```bash
frago browser detect --group research
```

The probe returns structured JSON with `challenge`, `type`, and `needs_human`. Without `--group`, `detect` lists installed browsers instead. See `frago book browser-anti-bot` for the three response tiers: interactive, invisible or static, and blocked.

### CDP Backend

The CDP backend is an explicit opt-in with `-b cdp`. Track B uses it internally. Use it directly for a truly headless instance or an isolated profile that does not touch the standing browser.

```bash
# Headless CDP instance on the default port 9222
frago browser -b cdp start --headless

# Keep the instance alive after the last command
frago browser -b cdp start --headless --keep-alive

# Stop the CDP instance
frago browser -b cdp stop
```

| Option | Notes |
|---|---|
| `--headless`, `--width`, `--height` | Window and headless shape; CDP only |
| `--window-x`, `--window-y` | Used with `--app` |
| `--port` | Whitelisted to `9222` and `9223` only |
| `--profile-dir` | Override the dedicated profile directory |
| `--no-kill` | Do not kill an existing process on the port first |
| `--keep-alive` | Leave the browser running after commands finish |
| `--browser` | CDP only; accepts `chrome`, `edge`, `chromium`, `cft` |
| `--app`, `--app-url` | Both backends; opens a borderless app window |
| `--void` | Removed; passing it fails with an explanation |
| `--reseed-profile` | Obsolete and ignored |

`--void` was removed because it only parked the window off screen, and macOS honored that for the first window only. Pick an ordinary window or `--headless`. `--reseed-profile` is ignored because the default backend uses the browser's own profile.

CDP profiles are separate from the user's browser: `~/.frago/profiles/<browser>/<port>/`, seeded once from the system profile on first launch. Chrome for Testing has no system profile, so `~/.frago/profiles/cft/<port>/` starts empty.

Ports are limited to two values. `9222` is the default and is shared with the Track B actor. `9223` belongs to the Track B camera. Any other port is rejected by the CLI.

### Profiles and Login State

The extension backend reuses the browser's existing login state. To sign in to a site, open it in the agent browser, sign in once, and the profile keeps the session across restarts. `frago browser stop` closes the browser and daemon; it does not erase the profile.

Under `-b cdp`, the profile lives under `~/.frago/profiles/<browser>/<port>/`. A standalone CDP profile carries its own cookies and logins, separate from the extension profile. When the virtual desktop stage is running, its actor uses `~/.frago/profiles/cft/9222/`.

## Track B: Virtual Desktop Stage

Track B is a scriptable virtual desktop that runs inside the frago package. It has no separate download. It shows a live tmux session, a browser window, an image viewer, and a video player on one stage, and it can record the stage as a video take.

```bash
# Check whether the stage is running
frago desktop status

# Bring the stage up or take it down
frago desktop up
frago desktop down

# Drive a browser window on the stage
frago desktop browser open https://example.com
```

`down` remembers the intent to stay stopped. A background service does not bring the stage back until you run `up` again. `down` also stops the actor browser on port 9222; the profile directory and its logins remain.

| Resource | Commands |
|---|---|
| Terminal (tmux) | `term run "<cmd>"`, `term read`, `term scroll` |
| Browser window | `browser open`, `browser click`, `browser scroll`, `browser read`, `browser mode` |
| Tabs | `tab open`, `tab switch`, `tab close` |
| Image viewer | `image open <path>` |
| Video player | `video open`, `video play`, `video pause`, `video seek` |
| Fullscreen HTML slides | `slide open <html>`, `slide close` |
| Caption bar | `strap show "<text>"`, `strap hide` |
| Voice narration | `say "<text>" --speak` (Edge TTS), `voice synth`, `voice stop` |
| Camera | `camera focus --ref <ref>`, `camera pan`, `camera reset` |
| Director storyboard | `play '<JSON steps>' [--name <title>]` |
| Recording | `rec start --name <n>`, `rec stop`, `rec play`, `rec take` |

`slide open` hands the whole screen to one local HTML file and covers every window. `strap show` hangs a broadcast-style caption bar over the picture. `say` shows subtitles by default; `--speak` adds Edge voice narration. `play` runs a storyboard of steps as one take.

### Stage Ports and Isolation

The stage owns both whitelisted CDP ports while it runs:

- **9222** runs the stage actor, a headless Chrome for Testing browser using `~/.frago/profiles/cft/9222/`.
- **9223** runs the camera, another headless Chrome for Testing instance, created when the camera comes up and torn down when recording stops.

Both instances are Chrome for Testing and nothing else. When the machine has no Chrome for Testing, the stage fetches it on the spot; when the fetch fails, the stage does not come up instead of taking over the user's Edge or Chrome.

Do not run `frago browser -b cdp start` while the stage is running. `-b cdp start` kills whatever holds the port unless you pass `--no-kill`, which would replace the actor and its login state. Check `frago desktop status` first; when the stage is stopped, 9222 is free.

### Read-Only Desktop View

The desktop page is a read-only display. Every change on it comes from a command. Reconnecting pages resend the latest state, so a brief disconnect during recording does not leave a black screen. Window actions activate the target window automatically; add `--observe` to `browser read`, `term read`, or `elements` when another agent is operating and you only want to read.

Full verbs, refs, voice channels, and recording rules live in `frago book desktop-usage`. Run `frago desktop <subcommand> --help` for the flags of one verb.

## Platform Notes

### Linux

- frago disables the browser sandbox automatically when running as root, and on Ubuntu 23.10+ when AppArmor blocks unprivileged user namespaces for a binary without an AppArmor profile. Set `FRAGO_NO_SANDBOX=1` to force it.
- Chrome for Testing needs system libraries such as `libnss3` and `libatk-1.0-0`. When a library is missing, the fetch reports the package and install command; the install needs sudo and frago does not run it.

### Windows

- Browser detection includes a registry lookup for installations outside standard paths.
- Edge ships with Windows 10 and 11, so it is the first fallback when Chrome for Testing cannot be fetched.

### macOS

- Browsers are detected under `/Applications/`.
- Chrome for Testing lives under `~/.frago/tools/chrome-for-testing/` and is not registered as a system browser.
- The stage starts a visible Chrome for Testing window before the headless pair. macOS gives icon clicks to the first registered instance of an app, so a headless instance first would leave a person clicking the Dock icon with no window.

## Troubleshooting

### Browser Not Found

```bash
frago browser check
frago browser detect
frago browser install
which microsoft-edge
which google-chrome
```

`frago browser install` fetches Chrome for Testing; add `--force` to upgrade to the latest version. `frago browser check` shows which browsers are available and which one `start` would pick.

### Bridge Not Connected

Bridge errors return structured JSON on stderr and a non-zero exit code:

| Code | Meaning | Hint |
|---|---|---|
| `socket-not-found` | Bridge socket does not exist | Run `frago browser start` |
| `bridge-unreachable` | Bridge socket refuses the connection | Run `frago browser start` |
| `-32003 EXTENSION_NOT_READY` | Extension is loaded but not ready | Run `frago browser start` |
| `-32004 COMMAND_FAILED` | A page command failed | No restart hint; fix the command or selector |
| `-32005 TIMEOUT` | A page command timed out | No restart hint; check the page state |

Only a missing bridge or `-32003 EXTENSION_NOT_READY` adds the `run: frago browser start` hint. `-32004` and `-32005` mean the extension is up; restarting the browser would close every other group's tabs and fix nothing.

### CDP Connection Failed

```bash
# Check the two whitelisted ports
lsof -i :9222 -i :9223

# If the stage is running, its actor owns 9222
frago desktop status

# Otherwise stop the CDP instance and start again
frago browser -b cdp stop
frago browser -b cdp start
```

### Permission Denied on Linux

```bash
export FRAGO_NO_SANDBOX=1
frago browser -b cdp start
```

## Related

- [Agent Cores](agent-cores.md) — execution kernels and profile activation
- [Recipes](recipes.md) — zero-token deterministic assets
- [User Guide](user-guide.md) — daily commands and cockpit navigation
- [Concepts](concepts.md) — shared context and the two workspaces
