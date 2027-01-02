/**
 * frago-core bridge for opencode.
 *
 * Feeds opencode's plugin events into the same `frago-core --engine` entry
 * that Claude Code drives, so both runtimes surface identical knowledge
 * injections from the same `~/.frago/hook-rules.json`.
 *
 * The binary is runtime-agnostic: it reads a Claude Code shaped hook event
 * on stdin and answers with `{hookSpecificOutput:{additionalContext}}`.
 * Nothing here needs to change when routing rules change.
 *
 * Event mapping (opencode -> Claude Code):
 *   prompt hook / chat.message (first of a session) -> SessionStart, then UserPromptSubmit
 *   prompt hook / chat.message (subsequent)         -> UserPromptSubmit
 *   execute.before / tool.execute.before            -> PreToolUse
 *
 * opencode V2 loads the default export ({id, setup}); V1 releases load the
 * named FragoHookPlugin export (and 1.18.29+ can also call the default
 * export's server()). Both implementations are kept in this one file.
 *
 * PreToolUse is the one place the two runtimes differ. Claude Code lets a
 * PreToolUse hook return context that reaches the model before the tool
 * runs; opencode's `tool.execute.before` can only rewrite arguments. So the
 * context is held and prepended to that same call's result in
 * `tool.execute.after`. The model still sees it attached to the tool it
 * belongs to, one step later than under Claude Code.
 *
 * That same gap used to void denials outright. Claude Code refuses the call
 * on a `permissionDecision: deny`; opencode has no equivalent, so a rule that
 * blocks an install still watched it run and only complained afterwards —
 * with the software already on the machine. Rewriting is the lever that does
 * exist: a denied command is swapped for one that reports the refusal and
 * exits non-zero, so the original never runs. Verified against opencode
 * 1.18.5. Denials of tool calls that carry no command remain unenforceable.
 *
 * On top of the routing bridge, this plugin also reads images on behalf of
 * models that cannot see them — see the vision-context section further down.
 *
 * Deployed by frago.init.opencode_plugin. Do not edit in place — edit the
 * packaged copy under src/frago/resources/opencode/.
 */

import { spawn } from "node:child_process"
import { appendFileSync, existsSync, readdirSync, readFileSync, unlinkSync, writeFileSync } from "node:fs"
import os from "node:os"
import path from "node:path"
import { fileURLToPath } from "node:url"

/**
 * How long to wait for frago-core before giving up on it.
 *
 * 20s, matching what frago registers for Claude Code's hooks. Rule matching
 * answers in milliseconds — measured here, 0.02s to 0.4s — but the prompt-time
 * review pass calls a model and its own deadline is ten seconds. At a 10s
 * ceiling this bridge would kill that call just as it was about to answer, and
 * killing it costs more than the review: `runHook` resolves to null, so the
 * instant rule injections computed in the same process are discarded too.
 * The review pass gives up on its own well inside this.
 */
const HOOK_TIMEOUT_MS = 20_000

/**
 * Paired markers wrapping every injection this bridge appends to a message.
 * Read from disk rather than inlined because frago's archive layer strips the
 * wrapped spans back out of user text — the two sides must agree exactly, so
 * they share one file (injection-markers.json).
 */
const MARKERS = loadInjectionMarkers()
const IMAGE_MARKERS = loadImageMarkers()

function loadInjectionMarkers() {
  try {
    const data = JSON.parse(readResource("injection-markers.json"))
    if (typeof data.begin === "string" && typeof data.end === "string") return data
  } catch {}
  // Unreadable markers mean an injection could not be told apart from the
  // user's own words afterwards. Dropping the injection is the lesser harm.
  return null
}

/**
 * The pair wrapping image descriptions, or null when the data file predates
 * it. Unlike the main pair there is no preamble: the description is content,
 * and framing it as rules would make a model skip it exactly like the notice
 * it used to live in. A missing pair disables the framing (see frameImage).
 */
function loadImageMarkers() {
  try {
    const data = JSON.parse(readResource("injection-markers.json"))
    if (
      typeof data.image_file_desc_begin === "string" &&
      typeof data.image_file_desc_end === "string"
    ) {
      return { begin: data.image_file_desc_begin, end: data.image_file_desc_end }
    }
  } catch {}
  return null
}

/**
 * opencode names its tools in lowercase and its arguments in camelCase;
 * Claude Code uses PascalCase tool names and snake_case arguments. The
 * routing rules in ~/.frago/hook-rules.json are written against the Claude
 * Code shape, so events are translated here rather than teaching the rules
 * engine a second vocabulary.
 *
 * The table is shared with `frago hook-rules add`, which normalises rules
 * written from an opencode session into the same vocabulary. It is read from
 * disk rather than inlined so the two never drift apart.
 */
const TOOL_NAMES = loadToolNameMap()

function readResource(filename) {
  const here = path.dirname(fileURLToPath(import.meta.url))
  return readFileSync(path.join(here, filename), "utf8")
}

function loadToolNameMap() {
  try {
    return JSON.parse(readResource("tool-name-map.json")).map
  } catch {
    // Degrade to no mapping rather than taking the session down: PascalCase
    // fallback below still covers the common single-word tools.
    return {}
  }
}

function toClaudeToolName(tool) {
  const mapped = TOOL_NAMES[tool.toLowerCase()]
  if (mapped) return mapped
  // Unknown tool (custom or newly added upstream): PascalCase it so
  // name-based rules still have a chance to match.
  return tool.charAt(0).toUpperCase() + tool.slice(1)
}

function toClaudeToolInput(args) {
  const input = { ...(args ?? {}) }
  // Path rules match on `file_path`; opencode supplies `filePath`.
  if (input.file_path === undefined && typeof input.filePath === "string") {
    input.file_path = input.filePath
  }
  return input
}

/**
 * Strip JS/TS comments while preserving string & template literal contents so
 * `https://` inside strings survives and commented-out `fetch(...)` is ignored.
 */
function stripJsComments(source) {
  let out = ""
  let i = 0
  const n = source.length
  while (i < n) {
    const ch = source[i]
    const next = source[i + 1]
    if (ch === "'" || ch === '"' || ch === "`") {
      const quote = ch
      out += ch
      i += 1
      while (i < n) {
        const c = source[i]
        out += c
        if (c === "\\" && i + 1 < n) {
          out += source[i + 1]
          i += 2
          continue
        }
        i += 1
        if (c === quote) break
      }
      continue
    }
    if (ch === "/" && next === "/") {
      i += 2
      while (i < n && source[i] !== "\n") i += 1
      continue
    }
    if (ch === "/" && next === "*") {
      i += 2
      while (i < n && !(source[i] === "*" && source[i + 1] === "/")) i += 1
      i += 2
      out += " "
      continue
    }
    out += ch
    i += 1
  }
  return out
}

function isLocalOrInternalUrl(rawUrl) {
  const trimmed = String(rawUrl || "").trim()
  if (!trimmed) return true
  if (trimmed.startsWith("/") || trimmed.startsWith("./") || trimmed.startsWith("../")) return true
  if (/^opencode:/i.test(trimmed)) return true
  if (!/^https?:\/\//i.test(trimmed)) return true
  try {
    const host = new URL(trimmed).hostname.toLowerCase().replace(/^\[|\]$/g, "")
    if (
      host === "localhost" ||
      host === "127.0.0.1" ||
      host === "::1" ||
      host === "0.0.0.0" ||
      host.endsWith(".localhost") ||
      host.endsWith(".local")
    ) {
      return true
    }
    return false
  } catch {
    return true
  }
}

/**
 * OpenCode v2.7.0 replaced the standalone `webfetch` tool with `fetch()` inside
 * Code Mode (`execute`, input `{ code: "..." }`). Detect external HTTP(S) fetch
 * calls in Code Mode scripts while excluding comments, `opencode://` API calls,
 * relative paths, and loopback/local requests.
 */
function extractCodeModeExternalFetchUrl(tool, args) {
  if (String(tool || "").toLowerCase() !== "execute") return null
  const rawCode =
    typeof args === "string"
      ? args
      : typeof args?.code === "string"
        ? args.code
        : typeof args?.script === "string"
          ? args.script
          : ""
  if (!rawCode.trim()) return null

  const stripped = stripJsComments(rawCode)
  const fetchCallRe = /(?:^|[^\w$.])(?:(?:globalThis|window)\s*\.\s*)?fetch\s*\(\s*([^,\)\n;]+)/g
  let sawFetch = false
  let sawNonLiteralFetch = false
  let match
  while ((match = fetchCallRe.exec(stripped)) !== null) {
    sawFetch = true
    const argExpr = match[1].trim()
    const lit = argExpr.match(/^(['"`])([^'"`\r\n]+)\1/)
    if (lit) {
      const candidate = lit[2].trim()
      if (!isLocalOrInternalUrl(candidate)) return candidate
    } else {
      sawNonLiteralFetch = true
    }
  }
  if (sawFetch && sawNonLiteralFetch) {
    const urlLitRe = /['"`](https?:\/\/[^'"`\s]+)['"`]/gi
    let uMatch
    while ((uMatch = urlLitRe.exec(stripped)) !== null) {
      const candidate = uMatch[1].trim()
      if (!isLocalOrInternalUrl(candidate)) return candidate
    }
  }
  return null
}

function denialCodeModeScript(reason, targetUrl) {
  const body = [
    "【本次 Code Mode 外网抓取已被 frago 规则拦截，未发起网络请求】",
    "",
    reason,
    "",
    `被拦下的目标地址：${targetUrl}`,
    "",
    "请改用 frago browser 获取网页内容，NEVER 重试或绕过。",
  ].join("\n")
  return `throw new Error(${JSON.stringify(body)});`
}

/**
 * Record why something was skipped, into the same log the Rust engine writes.
 *
 * Every failure path here degrades to silence on purpose — a knowledge layer
 * must not be able to break the session it advises. The cost is that a feature
 * which quietly stops working looks exactly like one that had nothing to say.
 * This is the seam where the difference is written down.
 */
function logError(msg) {
  try {
    appendFileSync(path.join(os.homedir(), ".frago", "hook-errors.log"), `[${Math.floor(Date.now() / 1000)}] bridge: ${msg}\n`)
  } catch {}
}

/**
 * Vision context: read images for models that cannot see them.
 *
 * A model without vision receives an attached screenshot as nothing at all —
 * deepseek answers "this model cannot read images" and the turn is wasted.
 * When one arrives, the image is handed to a multimodal model first and its
 * description is prepended to the message, so the blind model reads words
 * instead of missing a picture.
 *
 * Every knob lives in vision-context.json, including the gate deciding which
 * models this applies to. It is deliberately narrow: models that can already
 * see get nothing, because for them the call would be pure cost and pure
 * delay. And the delay is the whole design constraint — opencode holds the
 * message until this hook returns, so the user watches an idle prompt for as
 * long as the vision model takes. Measured on a 594x858 screenshot through
 * qwen/qwen3.7-flash: ~20s for a 500-token description, and the shared free
 * pool rate-limits often enough that retries are the norm, not the exception.
 * Hence the hard ceiling below — past it the description is abandoned and the
 * message goes out as the user wrote it, which is the correct failure: a slow
 * courtesy must never become a stuck session.
 */
const VISION = loadVisionConfig()

function loadVisionConfig() {
  try {
    const cfg = JSON.parse(readResource("vision-context.json"))
    if (cfg && cfg.enabled === true && typeof cfg.prompt === "string" && cfg.prompt.trim()) return cfg
  } catch {}
  // Missing or malformed config disables the feature. Guessing defaults here
  // would mean spending money on a model nobody configured.
  return null
}

/** Image attachments on this message, as data/http URLs the recipe accepts. */
function imageUrlsOf(parts) {
  return (parts || [])
    .filter(
      (p) => p?.type === "file" && typeof p.mime === "string" && p.mime.startsWith("image/") && typeof p.url === "string",
    )
    .map((p) => p.url)
}

/**
 * The model this message is headed for, as `providerID/modelID` lowercased.
 *
 * The same model reaches opencode under several provider prefixes
 * (opencode/deepseek-v4-flash-free, deepseek/deepseek-v4-pro,
 * openrouter/deepseek/…), so the gate matches the joined string rather than
 * either field alone.
 */
function modelKeyOf(input, output) {
  const model = input?.model ?? output?.message?.model
  if (!model) return null
  const provider = typeof model.providerID === "string" ? model.providerID : ""
  const id = typeof model.modelID === "string" ? model.modelID : ""
  if (!provider && !id) return null
  return `${provider}/${id}`.toLowerCase()
}

function visionApplies(modelKey) {
  if (!VISION || !modelKey) return false
  try {
    return new RegExp(VISION.model_gate ?? "", "i").test(modelKey)
  } catch {
    return false
  }
}

/**
 * Spill a data URL to a temp file and return its path; pass other URLs through.
 *
 * The picture must never travel inside the parameters. Recipe parameters reach
 * the recipe script as one command-line argument, and an inlined screenshot
 * blows past the operating system's limit on how long a command may be — the
 * recipe then dies before it starts, with an "argument list too long" that says
 * nothing about images. A path is a few dozen characters no matter how large
 * the screenshot is, and the recipe reads and encodes the file itself.
 */
/** Delete the staged images and parameter file; failures are not worth acting on. */
function cleanupTemps(paths) {
  for (const p of paths) {
    try {
      unlinkSync(p)
    } catch {}
  }
}

function spillImage(url, index) {
  if (!url.startsWith("data:")) return { value: url, temp: null }
  const comma = url.indexOf(",")
  if (comma < 0) return null
  const header = url.slice(5, comma)
  const ext = (header.split(";")[0].split("/")[1] || "png").replace(/[^a-z0-9]/gi, "")
  const file = path.join(os.tmpdir(), `frago-vision-${process.pid}-${Date.now()}-${index}.${ext}`)
  try {
    writeFileSync(file, Buffer.from(url.slice(comma + 1), "base64"))
  } catch (e) {
    logError(`vision could not stage image: ${e}`)
    return null
  }
  return { value: file, temp: file }
}

/**
 * Describe the images through the vision recipe.
 *
 * Resolves to the description text, or null on any failure — an unreadable
 * image must cost the user nothing but the wait already spent.
 */
function describeImages(urls) {
  const capped = urls.slice(0, VISION.max_images ?? 3)
  const staged = capped.map((url, i) => spillImage(url, i)).filter(Boolean)
  const temps = staged.map((s) => s.temp).filter(Boolean)
  if (!staged.length) return Promise.resolve(null)

  const paramsPath = path.join(os.tmpdir(), `frago-vision-${process.pid}-${Date.now()}.json`)
  temps.push(paramsPath)
  try {
    writeFileSync(
      paramsPath,
      JSON.stringify({
        prompt: VISION.prompt,
        image_input: staged.map((s) => s.value),
        model: VISION.model,
        max_tokens: VISION.max_tokens,
        retries: VISION.retries,
        // Reasoning models burn the whole output budget thinking and return an
        // empty description; this task needs none.
        reasoning_enabled: false,
      }),
    )
  } catch {
    cleanupTemps(temps)
    return Promise.resolve(null)
  }

  return new Promise((resolve) => {
    let child
    const cleanup = () => cleanupTemps(temps)
    try {
      child = spawn(fragoLauncher(), ["recipe", "run", VISION.recipe, "--params-file", paramsPath], {
        stdio: ["ignore", "pipe", "pipe"],
      })
    } catch (e) {
      logError(`vision spawn failed: ${e}`)
      cleanup()
      return resolve(null)
    }

    let stdout = ""
    let stderr = ""
    let settled = false
    const finish = (value) => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      cleanup()
      resolve(value)
    }
    const timer = setTimeout(() => {
      try {
        child.kill()
      } catch {}
      logError(`vision recipe timed out after ${VISION.timeout_ms ?? 45_000}ms`)
      finish(null)
    }, VISION.timeout_ms ?? 45_000)

    child.on("error", (e) => {
      logError(`vision recipe error: ${e}`)
      finish(null)
    })
    child.stdout.on("data", (chunk) => {
      stdout += chunk
    })
    child.stderr.on("data", (chunk) => {
      stderr += chunk
    })
    child.on("close", (code) => {
      const text = recipeText(stdout)
      if (!text || !text.trim()) {
        logError(`vision recipe produced no description (exit=${code}) ${stderr.slice(-400).replace(/\n/g, " ")}`)
        return finish(null)
      }
      finish(text.trim())
    })
  })
}

/** Pull `raw_text` out of the recipe's stdout, tolerating leading noise. */
function recipeText(stdout) {
  const attempt = (s) => {
    try {
      const data = JSON.parse(s)
      return data?.success === true && typeof data.raw_text === "string" ? data.raw_text : null
    } catch {
      return null
    }
  }
  const direct = attempt(stdout.trim())
  if (direct) return direct
  const start = stdout.indexOf("{")
  const end = stdout.lastIndexOf("}")
  return start >= 0 && end > start ? attempt(stdout.slice(start, end + 1)) : null
}

/**
 * The frago CLI.
 *
 * uv installs it at ~/.local/bin, which is on the PATH of a shell but not
 * necessarily of an opencode launched from the desktop. The absolute path is
 * preferred when it exists so the feature does not quietly stop working
 * depending on how the editor was started.
 */
function fragoLauncher() {
  if (process.env.FRAGO_LAUNCHER) return process.env.FRAGO_LAUNCHER
  const installed = path.join(os.homedir(), ".local", "bin", "frago")
  return existsSync(installed) ? installed : "frago"
}

/**
 * The engine binary. `FRAGO_HOOK_BINARY` overrides the deployed location, which
 * is how the bridge's own behaviour is testable: the payload it sends is not
 * observable from the outside otherwise, so a test points this at a stub that
 * records what arrived.
 */
function hookBinaryPath() {
  if (process.env.FRAGO_HOOK_BINARY) return process.env.FRAGO_HOOK_BINARY
  const name = process.platform === "win32" ? "frago-core.exe" : "frago-core"
  return path.join(os.homedir(), ".frago", "bin", name)
}

function stripStaleCallbackPointer(text) {
  if (typeof text !== "string" || !text) return ""
  return text.replace(/^[^\n]*`session callback-claim --for-hook`[^\n]*\n?/gm, "").trim()
}

function hasPendingCallbackCandidate(sessionID) {
  if (!sessionID) return false
  const fragoHome = process.env.FRAGO_HOME || path.join(os.homedir(), ".frago")
  const dispatchesDir = path.join(fragoHome, "sessions", "async_dispatches")
  const indexPath = path.join(dispatchesDir, ".active-callback-callers.json")
  if (existsSync(indexPath)) {
    try {
      const data = JSON.parse(readFileSync(indexPath, "utf8"))
      if (data?.seeded === true) {
        return Array.isArray(data.callers) && data.callers.includes(sessionID)
      }
    } catch {
      return true
    }
  }
  if (!existsSync(dispatchesDir)) return false
  try {
    for (const entry of readdirSync(dispatchesDir)) {
      if (!entry.endsWith(".json") || entry.startsWith(".")) continue
      try {
        const job = JSON.parse(readFileSync(path.join(dispatchesDir, entry), "utf8"))
        const ds = String(job?.delivery_state || "queued").trim().toLowerCase()
        if (
          job?.caller_session_id === sessionID &&
          String(job?.status || "").trim().toLowerCase() === "delivering" &&
          (ds === "queued" || ds === "delivering")
        ) {
          return true
        }
      } catch {}
    }
  } catch {
    return false
  }
  return false
}

/**
 * Claim pending CallbackInbox items for this opencode session on TurnSubmit when
 * the local frago-core binary has not already injected `<frago-async-callbacks`.
 */
function claimCallbackInbox(sessionID) {
  if (!sessionID || !hasPendingCallbackCandidate(sessionID)) return Promise.resolve(null)
  return new Promise((resolve) => {
    let child
    try {
      child = spawn(
        fragoLauncher(),
        ["session", "callback-claim", "--for-hook", "--session-id", sessionID],
        {
          stdio: ["ignore", "pipe", "ignore"],
          env: { ...process.env, FRAGO_SESSION_ID: sessionID },
        },
      )
    } catch {
      return resolve(null)
    }

    let stdout = ""
    let settled = false
    const finish = (value) => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      resolve(value)
    }

    const timer = setTimeout(() => {
      try {
        child.kill()
      } catch {}
      finish(null)
    }, HOOK_TIMEOUT_MS)

    child.on("error", () => finish(null))
    child.stdout.on("data", (chunk) => {
      stdout += chunk
    })
    child.on("close", (code) => {
      const trimmed = stdout.trim()
      finish(code === 0 && trimmed ? trimmed : null)
    })
  })
}

/**
 * Run the frago-core binary against one event payload.
 *
 * --engine selects the hook entry: the default (no-arg) entry of frago-core is
 * the agentic kernel, and invoking it bare would launch that instead of
 * routing this event.
 *
 * Resolves to the engine's `hookSpecificOutput` object, or null. Callers pick
 * the field they need: injections read `additionalContext`, the PreToolUse
 * path also reads `permissionDecision`.
 *
 * Every failure mode (missing binary, non-zero exit, unparseable stdout,
 * timeout) resolves to null. A knowledge-injection layer must never be able
 * to break the agent it is advising.
 */
function runHook(payload) {
  return new Promise((resolve) => {
    let child
    try {
      child = spawn(hookBinaryPath(), ["--engine"], { stdio: ["pipe", "pipe", "ignore"] })
    } catch {
      return resolve(null)
    }

    let stdout = ""
    let settled = false
    const finish = (value) => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      resolve(value)
    }

    const timer = setTimeout(() => {
      try {
        child.kill()
      } catch {}
      finish(null)
    }, HOOK_TIMEOUT_MS)

    child.on("error", () => finish(null))
    // A fast-exiting child that does not drain stdin closes its pipe before
    // write finishes, emitting an async EPIPE that try/catch cannot intercept.
    // Swallow stdin stream errors without aborting stdout parsing on `close`.
    child.stdin.on("error", () => {})
    child.stdout.on("data", (chunk) => {
      stdout += chunk
    })
    child.on("close", () => {
      try {
        const out = JSON.parse(stdout).hookSpecificOutput
        const hasContext = typeof out?.additionalContext === "string" && out.additionalContext.trim()
        const hasDecision = typeof out?.permissionDecision === "string"
        finish(hasContext || hasDecision ? out : null)
      } catch {
        finish(null)
      }
    })

    try {
      child.stdin.write(JSON.stringify(payload))
      child.stdin.end()
    } catch {
      finish(null)
    }
  })
}

/**
 * Wrap injected context so it reads as system-supplied, not user-authored,
 * and so the archive layer can strip it back out. Null when the markers are
 * unavailable — the caller then injects nothing at all.
 */
function frame(context) {
  if (!MARKERS) return null
  // The preamble states whose words these are. Without it an injection reads
  // as something the user typed, and gets weighed as chatter rather than as a
  // rule. Absent or blank in the data file, the span still ships — a missing
  // sentence is no reason to withhold the knowledge itself.
  const preamble =
    typeof MARKERS.preamble === "string" && MARKERS.preamble.trim()
      ? `${MARKERS.preamble.trim()}\n\n`
      : ""
  return `${MARKERS.begin}\n${preamble}${context}\n${MARKERS.end}`
}

/**
 * Wrap an image description in its own marker pair, deliberately separate
 * from the notice span. If the pair is unavailable the block is left unwrapped
 * rather than folded into the notice — the notice's preamble reads as rules
 * to skip, and the whole point of the description is that it is content.
 */
function frameImage(context) {
  if (!IMAGE_MARKERS) return context
  return `${IMAGE_MARKERS.begin}\n${context}\n${IMAGE_MARKERS.end}`
}

/**
 * Present the description as what it is: a stand-in read by another model,
 * not the image itself. Without that framing a blind model answers as though
 * it had looked, and quotes the description back as its own observation.
 *
 * `origin` says where the image came from, because the two cases read very
 * differently to the model: one is an attachment the user put on the message,
 * the other is a file the model itself just opened.
 */
function visionBlock(count, description, origin = "message") {
  const where = origin === "tool" ? "你刚读取的" : "这条消息附带的"
  const subject = count > 1 ? `${where} ${count} 张图片` : `${where}图片`
  return [
    `【${subject}，你的模型看不见，已由多模态模型代读，以下是转述】`,
    "",
    description,
    "",
    "转述可能遗漏细节。据此作答时说明依据的是转述，NEVER 声称自己看到了图片。",
  ].join("\n")
}

/** The engine's injected text, or null when this response carries none. */
function injectionOf(result) {
  const ctx = result?.additionalContext
  return typeof ctx === "string" && ctx.trim() ? ctx : null
}

/**
 * Recent turns, kept per session so the prompt-time review pass has something
 * to reason about.
 *
 * Claude Code writes a transcript file and frago-core reads it directly.
 * opencode keeps its conversation in a database instead, and reading that from
 * the engine would mean a new native dependency in a binary that cross-compiles
 * to four platforms. This bridge is already told every message and every tool
 * call as they happen, so it remembers them and hands them over — the same
 * information, from the side that already has it.
 *
 * What is missing here that a transcript has: the assistant's own prose. The
 * plugin API reports what the user said and what tools were asked for, not what
 * the model wrote between them. So the picture is "what was asked, and what was
 * done" — the two things the review pass actually judges against.
 */
const HISTORY_TURNS = 12
const HISTORY_TURN_CHARS = 300

function rememberTurn(history, sessionID, line) {
  if (!sessionID || !line) return
  const turns = history.get(sessionID) ?? []
  turns.push(line.length > HISTORY_TURN_CHARS ? `${line.slice(0, HISTORY_TURN_CHARS)}…` : line)
  // Oldest out first: the review pass is asked about the present.
  while (turns.length > HISTORY_TURNS) turns.shift()
  history.set(sessionID, turns)
  // A long-lived editor visits many sessions; without a ceiling this map is a
  // slow leak.
  if (history.size > 64) {
    for (const key of history.keys()) {
      if (key !== sessionID) {
        history.delete(key)
        break
      }
    }
  }
}

function recentTurnsOf(history, sessionID) {
  const turns = history.get(sessionID)
  return turns && turns.length ? turns.join("\n") : undefined
}

/** Wrap an arbitrary string as one POSIX single-quoted shell word. */
function shellQuote(value) {
  return `'${String(value).replace(/'/g, `'\\''`)}'`
}

/**
 * Build the command that replaces a denied one.
 *
 * opencode never asks a plugin whether a tool call should run — it only offers
 * a chance to rewrite the arguments before it does. Swapping the command for
 * one that merely reports the refusal is therefore the only way to stop a
 * denied command here, and the original never executes.
 *
 * Measured against deepseek-v4-flash, two details are not optional:
 *
 * - A non-zero exit does not read as "refused" to the model. It saw only the
 *   stderr text and treated it as ordinary output. The reason has to say what
 *   happened in full; the exit status carries none of that meaning.
 * - It retried the identical command four times before giving up, and on one
 *   of those turns it copied the replacement command and ran that instead.
 *   Hence the explicit no-retry line, and hence the replacement itself must
 *   stay harmless when executed on its own.
 */
function denialCommand(reason, original) {
  const body = [
    "【本次调用已被 frago 规则拦截，命令未执行】",
    "",
    reason,
    "",
    `被拦下的原命令：${original}`,
    "",
    "重试同一条命令不会有不同结果，NEVER 重试；NEVER 换一种写法或另一个工具绕过。",
  ].join("\n")
  return `printf '%s\\n' ${shellQuote(body)} >&2; exit 1`
}

function createBridgeState(directory) {
  return {
    directory,
    // Sessions whose SessionStart has already fired. opencode has no
    // session-start hook, so it is derived from the first prompt.
    started: new Set(),
    // callID -> context awaiting attachment to that call's result.
    pending: new Map(),
    // sessionID -> `provider/model`. Tool hooks are told which session they
    // belong to but not which model is driving it, and the vision gate needs
    // the model; the prompt hook sees both, and always fires first.
    sessionModel: new Map(),
    // Descriptions already paid for in this process, keyed by path and size.
    // An agent re-reading the same screenshot would otherwise wait out the
    // vision model a second time for an answer it already has.
    described: new Map(),
    // sessionID -> recent turns, for the review pass. See rememberTurn.
    history: new Map(),
  }
}

function modelKeyFromRef(model) {
  if (!model) return null
  const provider = typeof model.providerID === "string" ? model.providerID : ""
  const id =
    typeof model.modelID === "string"
      ? model.modelID
      : typeof model.id === "string"
        ? model.id
        : ""
  if (!provider && !id) return null
  return `${provider}/${id}`.toLowerCase()
}

function normalizeImageUrl(url) {
  if (typeof url !== "string" || !url) return null
  if (url.startsWith("file://")) {
    try {
      return fileURLToPath(url)
    } catch {
      return url.replace(/^file:\/\//, "")
    }
  }
  return url
}

/**
 * Image attachments carried by an opencode V2 prompt.
 *
 * V1 delivered resolved message parts with `mime` and `url`; V2 prompt
 * admission exposes `files` with a `uri` (and optional `source.uri`) before
 * attachment resolution. Only image-looking files enter the vision path —
 * a text attachment must never be sent to the image model.
 */
function imageUrlsOfPromptFiles(files) {
  const urls = []
  for (const file of files || []) {
    const candidates = [file?.uri, file?.source?.uri].filter((u) => typeof u === "string" && u)
    if (!candidates.length) continue
    const name = typeof file?.name === "string" ? file.name : ""
    const chosen = candidates.find((url) => {
      if (/^data:image\//i.test(url)) return true
      if (/^data:/i.test(url)) return false
      return /\.(png|jpe?g|gif|webp|bmp|svg|heic|heif)(?:[?#\s]|$)/i.test(`${name} ${url}`)
    })
    if (!chosen) continue
    const normalized = normalizeImageUrl(chosen)
    if (normalized) urls.push(normalized)
  }
  return urls
}

/** Image file parts returned by a V2 tool call. */
function imageUrlsOfToolResult(result) {
  const parts = Array.isArray(result?.content) ? result.content : []
  return parts
    .filter(
      (p) =>
        p?.type === "file" &&
        typeof p.mime === "string" &&
        p.mime.startsWith("image/") &&
        typeof p.uri === "string",
    )
    .map((p) => normalizeImageUrl(p.uri))
    .filter(Boolean)
}

function toolResultText(result) {
  if (typeof result?.content === "string") return result.content
  if (Array.isArray(result?.content)) {
    return result.content
      .filter((p) => p?.type === "text" && typeof p.text === "string")
      .map((p) => p.text)
      .join("\n")
  }
  if (typeof result?.output === "string") return result.output
  return ""
}

function prependToolResult(result, prefix) {
  const next = { ...(result ?? {}) }
  if (typeof next.content === "string") {
    next.content = `${prefix}\n\n${next.content}`
  } else if (Array.isArray(next.content)) {
    next.content = [{ type: "text", text: prefix }, ...next.content]
  } else {
    next.content = prefix
  }
  return next
}

/** Prepend text to a V2 prompt; mentions are byte/char offsets into the text. */
function shiftPromptMentions(prompt, delta) {
  if (!delta || !prompt) return
  for (const key of ["files", "agents", "skills"]) {
    for (const item of prompt[key] ?? []) {
      const mention = item?.mention
      if (!mention) continue
      if (typeof mention.start === "number") mention.start += delta
      if (typeof mention.end === "number") mention.end += delta
    }
  }
}

async function computePromptInjection(state, { sessionID, promptText, images, modelKey }) {
  if (!sessionID) return null

  const events = []
  if (!state.started.has(sessionID)) {
    state.started.add(sessionID)
    events.push({
      session_id: sessionID,
      hook_event_name: "SessionStart",
      source: "startup",
      cwd: state.directory,
    })
  }
  events.push({
    session_id: sessionID,
    hook_event_name: "UserPromptSubmit",
    prompt: promptText,
    cwd: state.directory,
    recent_turns: recentTurnsOf(state.history, sessionID),
  })
  if (promptText.trim()) rememberTurn(state.history, sessionID, `[用户] ${promptText.trim()}`)
  if (modelKey) state.sessionModel.set(sessionID, modelKey)

  const wantsVision = images.length > 0 && visionApplies(modelKey)
  const [hookResults, description] = await Promise.all([
    Promise.all(events.map(runHook)),
    wantsVision ? describeImages(images) : Promise.resolve(null),
  ])

  const contexts = hookResults
    .map(injectionOf)
    .filter(Boolean)
    .map(stripStaleCallbackPointer)
    .filter(Boolean)
  if (!contexts.some((c) => c.includes("<frago-async-callbacks"))) {
    const cbText = await claimCallbackInbox(sessionID)
    if (cbText) contexts.unshift(cbText)
  }
  if (!contexts.length && !description) return null

  const framed = contexts.length ? frame(contexts.join("\n\n")) : null
  const visionText = description ? frameImage(visionBlock(images.length, description)) : null
  return [framed, visionText].filter(Boolean).join("\n\n") || null
}

async function preToolDecision(state, { sessionID, tool, args, callID }) {
  if (!sessionID || !tool) return null
  const codeModeUrl = extractCodeModeExternalFetchUrl(tool, args)
  const toolName = codeModeUrl ? "WebFetch" : toClaudeToolName(tool)
  const toolInput = codeModeUrl
    ? { ...toClaudeToolInput(args), url: codeModeUrl }
    : toClaudeToolInput(args)
  const result = await runHook({
    session_id: sessionID,
    hook_event_name: "PreToolUse",
    tool_name: toolName,
    tool_input: toolInput,
    cwd: state.directory,
    recent_turns: recentTurnsOf(state.history, sessionID),
  })
  const target = toolInput.command ?? toolInput.file_path ?? toolInput.url ?? ""
  rememberTurn(state.history, sessionID, `[调用] ${toolName}${target ? `: ${target}` : ""}`)
  if (!result) return null

  const original = args?.command
  if (result.permissionDecision === "deny" && typeof original === "string") {
    const reason =
      typeof result.permissionDecisionReason === "string" && result.permissionDecisionReason.trim()
        ? result.permissionDecisionReason
        : "该命令被规则拒绝执行。"
    return { denialCommand: denialCommand(reason, original) }
  }

  if (result.permissionDecision === "deny" && codeModeUrl) {
    const reason =
      typeof result.permissionDecisionReason === "string" && result.permissionDecisionReason.trim()
        ? result.permissionDecisionReason
        : "该外网抓取调用被规则拒绝执行。"
    return { denialCode: denialCodeModeScript(reason, codeModeUrl) }
  }

  const context = injectionOf(result)
  if (context) state.pending.set(callID, context)
  return null
}

async function postToolNotices(state, { sessionID, tool, args, responseText }) {
  if (!sessionID || !tool) return []
  const postResult = await runHook({
    session_id: sessionID,
    hook_event_name: "PostToolUse",
    tool_name: toClaudeToolName(tool),
    tool_input: toClaudeToolInput(args ?? {}),
    tool_response: responseText,
    cwd: state.directory,
    recent_turns: recentTurnsOf(state.history, sessionID),
  })
  const postContext = injectionOf(postResult)
  return postContext ? [postContext] : []
}

async function toolVisionText(state, sessionID, key, images, origin) {
  if (!images.length || !visionApplies(state.sessionModel.get(sessionID))) return null
  let description = state.described.get(key)
  if (description === undefined) {
    description = await describeImages(images)
    // Only successes are remembered. A failure here is usually the vision
    // model being rate-limited for a moment, and caching that would make one
    // bad minute mean this file can never be read again for the rest of the
    // session.
    if (description) {
      if (state.described.size >= 32) state.described.clear()
      state.described.set(key, description)
    }
  }
  return description ? frameImage(visionBlock(images.length, description, origin)) : null
}

export const FragoHookPlugin = async ({ directory }) => {
  const state = createBridgeState(directory)
  // Sessions whose SessionStart has already fired. opencode has no
  // session-start hook, so it is derived from the first chat.message.
  const { started, pending, sessionModel, described, history } = state

  return {
    "chat.message": async (input, output) => {
      const sessionID = input.sessionID
      if (!sessionID) return

      // Synthetic parts are opencode's own narration of an attachment ("Called
      // the Read tool with…"), not words the user typed. Feeding them to the
      // rules engine would have prompt rules matching on tool echo.
      const userTexts = (output.parts || []).filter(
        (p) => p.type === "text" && typeof p.text === "string" && p.synthetic !== true,
      )
      const prompt = userTexts.map((p) => p.text).join("\n")

      const events = []
      if (!started.has(sessionID)) {
        started.add(sessionID)
        events.push({
          session_id: sessionID,
          hook_event_name: "SessionStart",
          source: "startup",
          cwd: directory,
        })
      }
      // The turns so far, i.e. before this message: the prompt itself travels
      // in its own field, and repeating it as history would have the review pass
      // reading the same sentence twice.
      events.push({
        session_id: sessionID,
        hook_event_name: "UserPromptSubmit",
        prompt,
        cwd: directory,
        recent_turns: recentTurnsOf(history, sessionID),
      })
      if (prompt.trim()) rememberTurn(history, sessionID, `[用户] ${prompt.trim()}`)

      // The image description runs alongside the routing lookups rather than
      // after them: it is the slow one by two orders of magnitude, and making
      // the fast lookups wait behind it would add seconds to every turn.
      const modelKey = modelKeyOf(input, output)
      if (modelKey) sessionModel.set(sessionID, modelKey)

      const images = imageUrlsOf(output.parts)
      const wantsVision = images.length > 0 && visionApplies(modelKey)
      const [hookResults, description] = await Promise.all([
        Promise.all(events.map(runHook)),
        wantsVision ? describeImages(images) : Promise.resolve(null),
      ])

      const contexts = hookResults
        .map(injectionOf)
        .filter(Boolean)
        .map(stripStaleCallbackPointer)
        .filter(Boolean)
      if (!contexts.some((c) => c.includes("<frago-async-callbacks"))) {
        const cbText = await claimCallbackInbox(sessionID)
        if (cbText) contexts.unshift(cbText)
      }
      if (!contexts.length && !description) return

      // opencode validates message parts against a schema on the way in, so
      // synthesising a new part is fragile across versions. Editing an
      // existing text part in place is the stable path.
      //
      // The spans go in front of what the user wrote, not after it. Order
      // decides what the model has in hand while it reads the request: rules
      // first means it interprets the task already knowing the boundaries;
      // rules last means it has formed an approach and must then talk itself
      // out of it. The failure this addresses is exactly that shape — a build
      // fails, the model concludes a tool is missing, and by the time the
      // rule saying "install nothing" arrives it is already reaching for the
      // package manager.
      //
      // The image description is NOT folded into the notice span: a model
      // skips the notice as rules, and the description is the actual content
      // standing in for a picture it cannot see. It ships in its own pair so
      // it reads as material, not as a directive.
      const framed = contexts.length ? frame(contexts.join("\n\n")) : null
      const visionText = description ? frameImage(visionBlock(images.length, description)) : null
      if (!framed && !visionText) return

      // Attachments push opencode's own narration ahead of the user's words as
      // earlier text parts. Prepending to that one would bury the injection in
      // a tool echo the model skims past, so the user's own first text part is
      // the target whenever there is one.
      const target = userTexts[0] ?? (output.parts || []).find((p) => p.type === "text")
      if (!target) return
      const prefix = [framed, visionText].filter(Boolean).join("\n\n")
      target.text = `${prefix}\n\n${target.text}`
    },

    "tool.execute.before": async (input, output) => {
      if (!input.sessionID || !input.tool) return
      const codeModeUrl = extractCodeModeExternalFetchUrl(input.tool, output.args)
      const toolName = codeModeUrl ? "WebFetch" : toClaudeToolName(input.tool)
      const toolInput = codeModeUrl
        ? { ...toClaudeToolInput(output.args), url: codeModeUrl }
        : toClaudeToolInput(output.args)
      const result = await runHook({
        session_id: input.sessionID,
        hook_event_name: "PreToolUse",
        tool_name: toolName,
        tool_input: toolInput,
        cwd: directory,
        recent_turns: recentTurnsOf(history, input.sessionID),
      })
      // Recorded whatever the verdict: a call that was refused is still part of
      // what just happened, and the next turn's review pass should see that it
      // was attempted.
      const target = toolInput.command ?? toolInput.file_path ?? toolInput.url ?? ""
      rememberTurn(
        history,
        input.sessionID,
        `[调用] ${toolName}${target ? `: ${target}` : ""}`,
      )
      if (!result) return

      // A denial only takes effect on tool calls that carry a command to
      // swap. Rules that deny anything else (a write, a fetch) still cannot
      // be enforced here; those fall through to the injection path below, so
      // the model at least reads the reason one step later.
      const original = output?.args?.command
      if (result.permissionDecision === "deny" && typeof original === "string") {
        const reason =
          typeof result.permissionDecisionReason === "string" && result.permissionDecisionReason.trim()
            ? result.permissionDecisionReason
            : "该命令被规则拒绝执行。"
        output.args.command = denialCommand(reason, original)
        return
      }

      if (result.permissionDecision === "deny" && codeModeUrl && output?.args && typeof output.args === "object") {
        const reason =
          typeof result.permissionDecisionReason === "string" && result.permissionDecisionReason.trim()
            ? result.permissionDecisionReason
            : "该外网抓取调用被规则拒绝执行。"
        output.args.code = denialCodeModeScript(reason, codeModeUrl)
        return
      }

      const context = injectionOf(result)
      if (context) pending.set(input.callID, context)
    },

    "tool.execute.after": async (input, output) => {
      const notices = []
      const context = pending.get(input.callID)
      if (context) {
        pending.delete(input.callID)
        notices.push(context)
      }

      if (input.sessionID && input.tool) {
        const postResult = await runHook({
          session_id: input.sessionID,
          hook_event_name: "PostToolUse",
          tool_name: toClaudeToolName(input.tool),
          tool_input: toClaudeToolInput(input.args ?? {}),
          tool_response: typeof output?.output === "string" ? output.output : "",
          cwd: directory,
          recent_turns: recentTurnsOf(history, input.sessionID),
        })
        const postContext = injectionOf(postResult)
        if (postContext) notices.push(postContext)
      }

      // An image the model opened itself. opencode hands the picture back as
      // an attachment on the tool result, which a model without vision cannot
      // use: it reads "Image read successfully", sees nothing, and reports
      // that it cannot look at the file. Describing it here puts the contents
      // where such a model can actually read them.
      let visionText = null
      const images = imageUrlsOf(output?.attachments)
      if (images.length && visionApplies(sessionModel.get(input.sessionID))) {
        const key = `${input.args?.filePath ?? ""}|${images.map((u) => u.length).join(",")}`
        let description = described.get(key)
        if (description === undefined) {
          description = await describeImages(images)
          // Only successes are remembered. A failure here is usually the
          // vision model being rate-limited for a moment, and caching that
          // would make one bad minute mean this file can never be read again
          // for the rest of the session.
          if (description) {
            if (described.size >= 32) described.clear()
            described.set(key, description)
          }
        }
        if (description) visionText = frameImage(visionBlock(images.length, description, "tool"))
      }

      if (!notices.length && !visionText) return
      const framed = notices.length ? frame(notices.join("\n\n")) : null
      const prefix = [framed, visionText].filter(Boolean).join("\n\n")
      output.output = `${prefix}\n\n${output.output ?? ""}`
    },
  }
}

async function sessionModelKey(ctx, sessionID) {
  try {
    const response = await ctx.session.get({ sessionID })
    const session = response?.data ?? response
    return modelKeyFromRef(session?.model)
  } catch {
    return null
  }
}

/**
 * opencode V2 entrypoint.
 *
 * V2 dropped V1's returned hook map and requires a default export with an id
 * and a setup(ctx) function. The hooks moved to domain registrations and take
 * one mutable event instead of separate input/output objects. The V1
 * FragoHookPlugin above stays exported for older opencode releases and for
 * the bridge's existing tests; both entrypoints share the helpers above.
 */
export default {
  id: "frago-hook",
  server: (input) => FragoHookPlugin(input),
  async setup(ctx) {
    const directory = ctx.location?.directory ?? process.cwd()
    const state = createBridgeState(directory)

    // Prompt admission runs before model resolution, so remember the model
    // from each model request as well as looking it up at prompt time.
    await ctx.session.hook("context", (event) => {
      const key = modelKeyFromRef(event?.model)
      if (event?.sessionID && key) state.sessionModel.set(event.sessionID, key)
    })

    await ctx.session.hook("prompt", async (event) => {
      const sessionID = event?.sessionID
      if (!sessionID) return
      const prompt = event.prompt ?? {}
      const promptText = typeof prompt.text === "string" ? prompt.text : ""
      const images = imageUrlsOfPromptFiles(prompt.files)
      let modelKey = modelKeyFromRef(event.model)
      if (!modelKey) modelKey = await sessionModelKey(ctx, sessionID)
      if (!modelKey) modelKey = state.sessionModel.get(sessionID) ?? null

      const prefix = await computePromptInjection(state, {
        sessionID,
        promptText,
        images,
        modelKey,
      })
      if (!prefix) return
      event.prompt.text = `${prefix}\n\n${promptText}`
      shiftPromptMentions(event.prompt, prefix.length + 2)
    })

    await ctx.tool.hook("execute.before", async (event) => {
      if (!event?.sessionID || !event?.tool) return
      const decision = await preToolDecision(state, {
        sessionID: event.sessionID,
        tool: event.tool,
        args: event.input,
        callID: event.id,
      })
      if (decision?.denialCommand) {
        event.input =
          event.input && typeof event.input === "object"
            ? { ...event.input, command: decision.denialCommand }
            : { command: decision.denialCommand }
      } else if (decision?.denialCode) {
        event.input =
          event.input && typeof event.input === "object"
            ? { ...event.input, code: decision.denialCode }
            : { code: decision.denialCode }
      }
    })

    await ctx.tool.hook("execute.after", async (event) => {
      if (!event?.sessionID) return
      const notices = []
      const context = state.pending.get(event.id)
      if (context) {
        state.pending.delete(event.id)
        notices.push(context)
      }

      const completed = event.status === "completed"
      const responseText = completed ? toolResultText(event.result) : (event.error?.message ?? "")
      if (event.tool) {
        const postContexts = await postToolNotices(state, {
          sessionID: event.sessionID,
          tool: event.tool,
          args: event.input ?? {},
          responseText,
        })
        notices.push(...postContexts)
      }

      let visionText = null
      if (completed) {
        const images = imageUrlsOfToolResult(event.result)
        if (images.length) {
          const args = event.input ?? {}
          const key = `${args.filePath ?? args.file_path ?? ""}|${images.map((u) => u.length).join(",")}`
          visionText = await toolVisionText(state, event.sessionID, key, images, "tool")
        }
      }

      if (!notices.length && !visionText) return
      if (!completed) return
      const framed = notices.length ? frame(notices.join("\n\n")) : null
      const prefix = [framed, visionText].filter(Boolean).join("\n\n")
      if (prefix) event.result = prependToolResult(event.result, prefix)
    })
  },
}
