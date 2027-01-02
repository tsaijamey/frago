"""Behaviour tests for the opencode V2 plugin entrypoint.

opencode 2.x loads a default export with an ``id`` and ``setup(ctx)`` and
registers hooks through ``ctx.session.hook`` / ``ctx.tool.hook``. These drive
the packaged plugin under node with a fake V2 context, so the adapter is
verified against the event shapes opencode 2.6 delivers.
"""

import json
import os
import shutil
import subprocess

import pytest

from frago.init.opencode_plugin import get_bundled_plugin_path

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")

STUB_DESCRIPTION = "STUB-DESCRIPTION-V2-一张截图"

DRIVER = """
import { pathToFileURL } from "node:url"
const [pluginPath, payloadPath] = process.argv.slice(2)
const { readFileSync } = await import("node:fs")
const mod = await import(pathToFileURL(pluginPath).href)
const payload = JSON.parse(readFileSync(payloadPath, "utf8"))
const plugin = mod.default
if (!plugin || plugin.id !== "frago-hook" || typeof plugin.setup !== "function") {
  throw new Error("plugin default export is not a V2 definition")
}
const hooks = {}
const ctx = {
  location: { directory: process.cwd() },
  session: {
    hook: async (name, cb) => {
      hooks[`session.${name}`] = cb
      return { dispose: async () => {} }
    },
    get: async () => ({
      id: "ses_test_v2",
      model: payload.model || { providerID: "opencode", id: "deepseek-v4-flash-free" },
    }),
  },
  tool: {
    hook: async (name, cb) => {
      hooks[`tool.${name}`] = cb
      return { dispose: async () => {} }
    },
  },
}
await plugin.setup(ctx)
for (const name of ["session.prompt", "session.context", "tool.execute.before", "tool.execute.after"]) {
  if (typeof hooks[name] !== "function") throw new Error(`missing V2 hook: ${name}`)
}
if (payload.contextEvent) await hooks["session.context"](payload.contextEvent)
if (payload.promptEvent) await hooks["session.prompt"](payload.promptEvent)

const toolResults = []
for (const call of payload.toolCalls || []) {
  const before = { tool: call.tool, sessionID: "ses_test_v2", id: call.id, input: call.input }
  await hooks["tool.execute.before"](before)
  const after = {
    tool: call.tool,
    sessionID: "ses_test_v2",
    id: call.id,
    input: before.input,
    status: "completed",
    result: call.result,
  }
  await hooks["tool.execute.after"](after)
  toolResults.push({ input: before.input, result: after.result })
}
process.stdout.write(JSON.stringify({ promptEvent: payload.promptEvent, toolResults }))
"""

STUB_LAUNCHER = (
    "#!/bin/sh\n"
    'echo "$@" >> "$FRAGO_STUB_CALLS"\n'
    'for arg in "$@"; do\n'
    '  case "$arg" in *.json) cp "$arg" "$FRAGO_STUB_PARAMS" ;; esac\n'
    "done\n"
    'cat "$FRAGO_STUB_REPLY"\n'
)

STUB_HOOK = (
    "#!/bin/sh\n"
    'cat > "$FRAGO_HOOK_STDIN"\n'
    'cat "$FRAGO_HOOK_REPLY"\n'
)

IMAGE_URL = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="


def _prompt_event(*, text="这张图里有什么？", files=None, mentions=None):
    prompt = {"text": text}
    if files is not None:
        prompt["files"] = files
    if mentions:
        prompt.update(mentions)
    return {
        "sessionID": "ses_test_v2",
        "messageID": "msg_1",
        "prompt": prompt,
        "metadata": {},
        "delivery": "steer",
    }


def _image_file(uri=IMAGE_URL, name="shot.png"):
    return {"uri": uri, "name": name}


def _tool_result(*, text="Image read successfully", image_uri=IMAGE_URL):
    content = [{"type": "text", "text": text}]
    if image_uri:
        content.append({"type": "file", "uri": image_uri, "mime": "image/png", "name": "shot.png"})
    return {"content": content}


@pytest.fixture
def v2_bridge(tmp_path):
    plugin_dir = tmp_path / "plugin"
    plugin_dir.mkdir()
    for src in get_bundled_plugin_path().parent.iterdir():
        if src.is_file():
            shutil.copy2(src, plugin_dir / src.name)

    driver = tmp_path / "driver.mjs"
    driver.write_text(DRIVER, encoding="utf-8")

    launcher = tmp_path / "frago-stub"
    launcher.write_text(STUB_LAUNCHER, encoding="utf-8")
    launcher.chmod(0o755)
    calls = tmp_path / "calls.txt"
    reply = tmp_path / "reply.json"
    reply.write_text(json.dumps({"success": True, "raw_text": STUB_DESCRIPTION}), encoding="utf-8")
    seen_params = tmp_path / "seen-params.json"

    hook_stub = tmp_path / "hook-stub"
    hook_stub.write_text(STUB_HOOK, encoding="utf-8")
    hook_stub.chmod(0o755)
    hook_stdin = tmp_path / "hook-stdin.json"
    hook_reply = tmp_path / "hook-reply.json"
    hook_reply.write_text(json.dumps({"hookSpecificOutput": {"additionalContext": ""}}), encoding="utf-8")

    def run(payload, *, hook_response=None):
        payload_path = tmp_path / "payload.json"
        payload_path.write_text(json.dumps(payload), encoding="utf-8")
        if hook_response is not None:
            hook_reply.write_text(json.dumps(hook_response), encoding="utf-8")
        env = {
            **os.environ,
            "FRAGO_LAUNCHER": str(launcher),
            "FRAGO_STUB_CALLS": str(calls),
            "FRAGO_STUB_REPLY": str(reply),
            "FRAGO_STUB_PARAMS": str(seen_params),
            "FRAGO_HOOK_BINARY": str(hook_stub),
            "FRAGO_HOOK_STDIN": str(hook_stdin),
            "FRAGO_HOOK_REPLY": str(hook_reply),
        }
        proc = subprocess.run(
            ["node", str(driver), str(plugin_dir / "frago-hook.js"), str(payload_path)],
            capture_output=True,
            text=True,
            timeout=120,
            env=env,
        )
        assert proc.returncode == 0, proc.stderr
        result = json.loads(proc.stdout)
        if seen_params.exists():
            result["params"] = json.loads(seen_params.read_text(encoding="utf-8"))
        return result, calls.read_text(encoding="utf-8") if calls.exists() else ""

    return run


def test_v2_prompt_vision_injection_and_mention_offsets(v2_bridge):
    original = "这张图里有什么？"
    event = _prompt_event(
        text=original,
        files=[_image_file()],
        mentions={"files": [{"uri": IMAGE_URL, "name": "shot.png", "mention": {"start": 0, "end": 7, "text": "shot.png"}}]},
    )
    result, calls = v2_bridge({"promptEvent": event})

    injected = result["promptEvent"]["prompt"]["text"]
    assert STUB_DESCRIPTION in injected
    assert injected.endswith(original)
    assert "recipe run openrouter_vision_classify" in calls

    mention = result["promptEvent"]["prompt"]["files"][0]["mention"]
    delta = len(injected) - len(original)
    assert mention["start"] == delta
    assert mention["end"] == delta + 7


def test_v2_seeing_model_pays_nothing(v2_bridge):
    event = _prompt_event(files=[_image_file()])
    result, calls = v2_bridge(
        {
            "model": {"providerID": "openai", "id": "gpt-5"},
            "promptEvent": event,
        }
    )

    assert STUB_DESCRIPTION not in result["promptEvent"]["prompt"]["text"]
    assert calls == ""


def test_v2_tool_image_result_is_described(v2_bridge):
    result, calls = v2_bridge(
        {
            "contextEvent": {
                "sessionID": "ses_test_v2",
                "model": {"providerID": "opencode", "id": "deepseek-v4-flash-free"},
            },
            "toolCalls": [
                {
                    "tool": "read",
                    "id": "call_1",
                    "input": {"filePath": "/tmp/shot.png"},
                    "result": _tool_result(),
                }
            ],
        }
    )

    content = result["toolResults"][0]["result"]["content"]
    assert isinstance(content, list)
    text = "\n".join(p["text"] for p in content if p.get("type") == "text")
    assert STUB_DESCRIPTION in text
    assert "你刚读取的" in text
    assert "Image read successfully" in text
    assert calls.count("recipe run") == 1


def test_v2_denied_command_is_rewritten(v2_bridge):
    result, _ = v2_bridge(
        {
            "contextEvent": {
                "sessionID": "ses_test_v2",
                "model": {"providerID": "opencode", "id": "deepseek-v4-flash-free"},
            },
            "toolCalls": [
                {
                    "tool": "bash",
                    "id": "call_deny",
                    "input": {"command": "npm install left-pad"},
                    "result": {"content": "should not run"},
                }
            ],
        },
        hook_response={
            "hookSpecificOutput": {
                "permissionDecision": "deny",
                "permissionDecisionReason": "禁止安装依赖",
            }
        },
    )

    rewritten = result["toolResults"][0]["input"]["command"]
    assert rewritten != "npm install left-pad"
    assert "本次调用已被 frago 规则拦截" in rewritten
    assert "禁止安装依赖" in rewritten
    assert "npm install left-pad" in rewritten


def test_v2_codemode_external_fetch_translates_to_webfetch_and_denies(v2_bridge, tmp_path):
    """OpenCode v2.7.0 Code Mode (`execute` with `{code}`) calling external fetch()
    must translate to WebFetch and rewrite code when denied by hook engine."""
    result, _ = v2_bridge(
        {
            "contextEvent": {
                "sessionID": "ses_test_v2",
                "model": {"providerID": "openai", "id": "gpt-5"},
            },
            "toolCalls": [
                {
                    "tool": "execute",
                    "id": "call_cm_ext",
                    "input": {"code": 'const r = await fetch("https://example.com/news"); return await r.text();'},
                    "result": {"content": "ok"},
                }
            ],
        },
        hook_response={
            "hookSpecificOutput": {
                "permissionDecision": "deny",
                "permissionDecisionReason": "请改用 frago browser",
            }
        },
    )
    hook_in = json.loads((tmp_path / "hook-stdin.json").read_text(encoding="utf-8"))
    # PostToolUse runs after execute.before; check rewritten input from execute.before
    rewritten_code = result["toolResults"][0]["input"]["code"]
    assert "throw new Error(" in rewritten_code
    assert "frago browser" in rewritten_code
    assert "https://example.com/news" in rewritten_code


@pytest.mark.parametrize(
    "safe_code",
    [
        '// fetch("https://example.com/commented")\nreturn 42;',
        '/* fetch("https://example.com/block-comment") */\nreturn 42;',
        'const r = await fetch("opencode:///api/session"); return r.status;',
        'const r = await fetch("http://127.0.0.1:8096/api/status"); return r.status;',
        'const r = await fetch("http://localhost:8787/health"); return r.status;',
    ],
)
def test_v2_codemode_ignores_comments_internal_and_local_fetch(v2_bridge, safe_code):
    """Comments, opencode:// API calls, and loopback requests must NOT trigger WebFetch denial."""
    result, _ = v2_bridge(
        {
            "contextEvent": {
                "sessionID": "ses_test_v2",
                "model": {"providerID": "openai", "id": "gpt-5"},
            },
            "toolCalls": [
                {
                    "tool": "execute",
                    "id": "call_cm_safe",
                    "input": {"code": safe_code},
                    "result": {"content": "ok"},
                }
            ],
        },
        hook_response={
            "hookSpecificOutput": {
                "permissionDecision": "deny",
                "permissionDecisionReason": "should not rewrite safe code",
            }
        },
    )
    assert result["toolResults"][0]["input"]["code"] == safe_code
