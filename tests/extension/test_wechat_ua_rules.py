"""Tests for the bundled extension's WeChat built-in browser compatibility layer."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

import frago

BUNDLE_DIR = Path(frago.__file__).parent / "_resources" / "extension_bundle"
MANIFEST_PATH = BUNDLE_DIR / "manifest.json"
RULES_PATH = BUNDLE_DIR / "rules" / "wechat_ua.json"
SPOOF_JS_PATH = BUNDLE_DIR / "content" / "wechat_ua_spoof.js"

_MATCH_PATTERN_RE = re.compile(
    r"^(<all_urls>|(https?|file|ftp|\*)://(\*|\*\.[^/*?]+|[^/*?]+)/[^?]*)$"
)


def _load_manifest() -> dict:
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


def _load_rules() -> list[dict]:
    return json.loads(RULES_PATH.read_text(encoding="utf-8"))


def _extract_js_ua() -> str:
    src = SPOOF_JS_PATH.read_text(encoding="utf-8")
    m = re.search(r"const\s+WECHAT_UA\s*=\s*(.*?);\s*$", src, re.S | re.M)
    assert m, "WECHAT_UA constant not found in wechat_ua_spoof.js"
    parts = re.findall(r'"([^"]*)"', m.group(1))
    assert parts, "WECHAT_UA string literals not found"
    return "".join(parts)


def _url_filter_to_regex(url_filter: str) -> str:
    """Translate the subset of Chromium DNR urlFilter syntax used here into regex."""
    assert url_filter.startswith("||"), f"expected domain anchor: {url_filter}"
    body = url_filter[2:]
    out: list[str] = [r"^https?://(?:[^/?#]+\.)?"]
    for ch in body:
        if ch == "^":
            # DNR separator: any char except [A-Za-z0-9_-.%], or end of URL.
            out.append(r"(?:[^A-Za-z0-9_\-.%]|$)")
        else:
            out.append(re.escape(ch))
    return "".join(out)


def _any_rule_matches(url: str) -> bool:
    for rule in _load_rules():
        pattern = _url_filter_to_regex(rule["condition"]["urlFilter"])
        if re.search(pattern, url, re.IGNORECASE):
            return True
    return False


def test_manifest_registers_wechat_dnr_and_main_world_script():
    manifest = _load_manifest()
    assert "declarativeNetRequestWithHostAccess" in manifest["permissions"]

    resources = manifest["declarative_net_request"]["rule_resources"]
    rule_entry = next((r for r in resources if r.get("id") == "wechat_ua_ruleset"), None)
    assert rule_entry is not None
    assert rule_entry["enabled"] is True
    assert (BUNDLE_DIR / rule_entry["path"]).is_file()

    # Every content script match pattern must be valid in Chromium (no `?` in path).
    for cs in manifest["content_scripts"]:
        for pattern in cs["matches"]:
            assert _MATCH_PATTERN_RE.match(pattern), f"invalid match pattern: {pattern}"

    spoof_entry = next(
        (cs for cs in manifest["content_scripts"] if "content/wechat_ua_spoof.js" in cs["js"]),
        None,
    )
    assert spoof_entry is not None
    assert spoof_entry["run_at"] == "document_start"
    assert spoof_entry["world"] == "MAIN"
    assert (BUNDLE_DIR / "content/wechat_ua_spoof.js").is_file()


def test_dnr_rules_structure_and_ua_consistency():
    rules = _load_rules()
    assert len(rules) >= 2
    expected_ua = _extract_js_ua()
    assert "MicroMessenger/" in expected_ua
    assert "MacWechat/" in expected_ua

    ids: set[int] = set()
    for rule in rules:
        rid = rule["id"]
        assert isinstance(rid, int) and rid >= 1
        assert rid not in ids, f"duplicate rule id: {rid}"
        ids.add(rid)
        assert rule["action"]["type"] == "modifyHeaders"

        headers = {h["header"].lower(): h for h in rule["action"]["requestHeaders"]}
        assert headers["user-agent"]["operation"] == "set"
        assert headers["user-agent"]["value"] == expected_ua
        for ch in ("sec-ch-ua", "sec-ch-ua-mobile", "sec-ch-ua-platform"):
            assert headers[ch]["operation"] == "remove"

        cond = rule["condition"]
        assert "regexFilter" not in cond, "prefer urlFilter to avoid RE2 memoryLimitExceeded"
        assert cond["urlFilter"].startswith("||mp.weixin.qq.com/")
        assert cond["isUrlFilterCaseSensitive"] is False
        assert set(cond["resourceTypes"]) == {"main_frame", "sub_frame", "xmlhttprequest"}


@pytest.mark.parametrize(
    "url",
    [
        "https://mp.weixin.qq.com/s/CPXKeb6AWjxoTQl6yRMmTQ",
        "http://mp.weixin.qq.com/s/CPXKeb6AWjxoTQl6yRMmTQ",
        "https://mp.weixin.qq.com/s?__biz=MzI5MTYzMzA5Nw==&mid=2247496871&idx=1&sn=abc",
        "https://mp.weixin.qq.com/s",
        "https://mp.weixin.qq.com/s/CPXKeb6AWjxoTQl6yRMmTQ?nwr_flag=1#wechat_redirect",
        "https://mp.weixin.qq.com/mp/appmsg/show?__biz=123",
        "https://mp.weixin.qq.com/mp/wappoc_appmsgcaptcha?poc_token=xyz&target_url=abc",
        "https://mp.weixin.qq.com/mp/getappmsgext?__biz=123",
        "https://mp.weixin.qq.com/mp/appmsg_comment?action=getcomment",
        "https://mp.weixin.qq.com/mp/homepage?__biz=123",
        "https://mp.weixin.qq.com/mp/profile_ext?action=home",
        "https://mp.weixin.qq.com/mp/rumor?action=info",
    ],
)
def test_dnr_rules_match_wechat_article_urls(url: str):
    assert _any_rule_matches(url), f"expected match for {url}"


@pytest.mark.parametrize(
    "url",
    [
        "https://mp.weixin.qq.com/cgi-bin/home?t=home/index&lang=zh_CN&token=123",
        "https://mp.weixin.qq.com/cgi-bin/appmsg?t=media/appmsg_edit",
        "https://mp.weixin.qq.com/wxamp/index/index",
        "https://mp.weixin.qq.com/merchant/store",
        "https://mp.weixin.qq.com/search?q=test",
        "https://mp.weixin.qq.com/",
        "https://example.com/s/CPXKeb6AWjxoTQl6yRMmTQ",
        "https://fake-mp.weixin.qq.com/s/CPXKeb6AWjxoTQl6yRMmTQ",
    ],
)
def test_dnr_rules_exclude_admin_and_unrelated_urls(url: str):
    assert not _any_rule_matches(url), f"unexpected match for {url}"


def test_spoof_script_runtime_behavior_in_node():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")

    expected_ua = _load_rules()[0]["action"]["requestHeaders"][0]["value"]
    driver = f"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const src = fs.readFileSync({json.dumps(str(SPOOF_JS_PATH))}, "utf8");
const ORIGINAL_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Chrome/158.0.0.0 Safari/537.36";

function runOn(href) {{
  const parsed = new URL(href);
  function Navigator() {{}}
  Object.defineProperty(Navigator.prototype, "userAgent", {{
    get: () => ORIGINAL_UA,
    configurable: true,
  }});
  Object.defineProperty(Navigator.prototype, "appVersion", {{
    get: () => ORIGINAL_UA.replace(/^Mozilla\\//, ""),
    configurable: true,
  }});
  const nav = new Navigator();
  const sandbox = {{
    location: parsed,
    Navigator,
    navigator: nav,
  }};
  sandbox.globalThis = sandbox;
  sandbox.window = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(src, sandbox);
  // Idempotent second run.
  vm.runInContext(src, sandbox);
  return {{
    ua: sandbox.navigator.userAgent,
    appVersion: sandbox.navigator.appVersion,
    hasBridge: "WeixinJSBridge" in sandbox,
  }};
}}

for (const u of [
  "https://mp.weixin.qq.com/s/CPXKeb6AWjxoTQl6yRMmTQ",
  "https://mp.weixin.qq.com/s?__biz=MzI5MTYzMzA5Nw==&mid=1",
  "https://mp.weixin.qq.com/mp/wappoc_appmsgcaptcha?poc_token=abc",
]) {{
  const r = runOn(u);
  assert.equal(r.ua, {json.dumps(expected_ua)}, u);
  assert.equal(r.appVersion, {json.dumps(expected_ua.replace("Mozilla/", "", 1))}, u);
  assert.equal(r.hasBridge, false, u);
}}

for (const u of [
  "https://mp.weixin.qq.com/cgi-bin/home?t=home/index",
  "https://mp.weixin.qq.com/search?q=test",
  "https://example.com/s/abc",
]) {{
  const r = runOn(u);
  assert.equal(r.ua, ORIGINAL_UA, u);
  assert.equal(r.hasBridge, false, u);
}}
console.log("OK");
"""
    proc = subprocess.run([node, "-e", driver], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"node failed:\nstdout={proc.stdout}\nstderr={proc.stderr}"
    assert proc.stdout.strip() == "OK"
