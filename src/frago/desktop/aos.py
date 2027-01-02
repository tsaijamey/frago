"""aos —— agent_os 的短指令入口。

只做三件事：把短语解析成 broker 现有的 op、按注册表找到目标实例、POST 到它的
/control。**broker 协议一条不改**——这里没有任何 broker 不认识的 op，凡是 broker
没有的能力（term read / browser read / wait）都由现有 op 组合出来，组合逻辑留在
本文件内。

为什么要有这一层：手拼 JSON POST 又长又易错，但那只是次要理由。真正的理由是这些
指令将来是训练特定小模型的语料，形状必须干净、统一、可学。所以语法遵守三条硬约束：

  同一语义只有一种写法。不做别名、不做简写、不做分号串联——那些是给人的便利，
  对模型是噪声，等价形式泛滥会让训练样本形状不一致。

  复用模型预训练见过的语法家族：`资源 动词 --具名参数`（kubectl / docker / gh 同族）。
  禁止用裸位置参数携带多个不同含义的值——`cursor 1300 420 700` 靠位置携带语义，
  模型得记住"第三位是毫秒"这种脆弱约定，且新增参数会让历史样本全部作废。
  单个自然宾语可以是位置参数（`browser open <url>`），那不需要记约定。

  动词自带意图。有目标的移动（mouse to）与无目标的闲晃（mouse drift）是两个动词，
  不是同一动词的两种参数——两类样本分布因此天然分离。

输出恒为单行 JSON，成功失败都是；失败 exit 非 0，且原样透出 broker 的错误。
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.request
from contextlib import suppress
from pathlib import Path

from . import (
    health,  # 启动自检，与 stage.py 共用同一份实现
    refs,  # page: 的判型，与 broker 共用同一份
    registry,  # 与 broker / stage 共用注册表语义
)

HERE = Path(__file__).parent


class Fail(Exception):
    """带结构化载荷的失败。载荷原样进 stdout，不重新措辞。"""

    def __init__(self, payload: dict):
        super().__init__(payload.get("error", "failed"))
        self.payload = payload


def die(error: str, **extra) -> Fail:
    return Fail({"ok": False, "error": error, **extra})


# ── 实例寻址：这台电脑上只有一个虚拟桌面 ──
#
# 早先支持多实例，代价是每条指令都要先回答"打给哪一台"：显式参数、环境变量、
# 单实例隐式绑定、多实例拒绝猜测，四条分支。猜错的后果是指令打在另一块画面上
# 而回执一切正常，事后极难发现。
#
# 虚拟桌面是台单数的东西——这台电脑上一个虚拟机器、一个看它的地址。收成唯一
# 之后，寻址这件事连同那类事故一起消失了。

def pick_instance(_explicit: str | None = None) -> dict:
    """这台电脑上只有一个虚拟桌面，所以没有"打给哪一台"这个问题。"""
    rec = registry.read_instance(registry.DEFAULT_ID)
    if not rec:
        raise die("虚拟桌面还没建起来", hint="用 `frago desktop up` 创建")
    return require_running(rec)


def require_running(rec: dict) -> dict:
    """"没在跑"与"不存在"是两种状态，不得都报成找不到。

    身份固定，所以 stopped 的实例拉起来还是同一个 content_id，人那个标签页每秒
    重连一次会自行恢复——这句提示能省掉一次"为什么画面没了"的排查。
    """
    if rec.get("status") != "running":
        raise die(
            f"实例 {rec['id']} 存在但没在运行",
            hint=f"用 `frago desktop up --id {rec['id']}` 拉起（身份不变，桌面页会自行重连）",
            instance={"id": rec["id"], "status": rec.get("status"),
                      "desktop_url": rec.get("desktop_url")},
        )
    return rec


def control_url(rec: dict) -> str:
    return f"http://127.0.0.1:{rec['port']}/control"


# ── 读超时：停录单列一档 ──
#
# 其余动词全是毫秒到秒级，180 秒绰绰有余。停录不是——它在 broker 那边要跑完
# 编码、抽帧、冻帧检测三样，耗时跟片长走：实测一条 10 分半的片子约 4 分钟。
# 于是"读超时 180 秒"这个定数对停录恒为假，长镜头必踩。
#
# 踩上去之后的形态才是真正的缺陷：读超时抛的是 TimeoutError，它**不是**
# urllib.error.URLError 的子类，下面那个 except 分支盖不住它。于是这一层
# "恒为单行 JSON"的承诺在这里破了——调用方拿不到片子路径、拿不到自检指标，
# 也无从判断片子到底成没成。等这个信号的脚本会一直等下去。
DEFAULT_POST_TIMEOUT = 180.0
# 停录给到 30 分钟。**刻意不设成无限等**：broker 真卡死时无限等会把调用方
# 一起挂住，而挂住的调用方连"我在等什么"都说不出来。
RECORD_STOP_TIMEOUT = 1800.0


def _is_record_stop(steps: list[dict]) -> bool:
    return any(s.get("op") == "record.stop" for s in steps)


def _waits_on_speech(steps: list[dict]) -> bool:
    """这一批要不要等语音讲完。排着十几句旁白时，180 秒的读超时同样恒为假。"""
    return any(s.get("op") == "speech.wait"
               or (s.get("op") == "say" and s.get("speak") and not s.get("async"))
               for s in steps)


def _stopping_clip(rec: dict) -> dict:
    """停录之前先问一句它在录哪一段。

    超时回执要说得出片子叫什么、会落在哪，而 broker 一进编码就把 name 清了
    （`StageRecorder.stop` 里 `self.name = None` 排在编码之前），事后问不出来。
    问不到就留白——编不出来的路径比没有路径更坏。
    """
    try:
        st = get_status(rec, timeout=5.0)
    except Exception:  # noqa: BLE001 —— 问不到就留白，不许让它掀翻停录
        return {}
    r = st.get("recorder") or {}
    name, clips_dir = r.get("clip"), r.get("clips_dir")
    if not name:
        return {}
    out = {"clip": name}
    if clips_dir:
        out["output"] = str(Path(clips_dir) / f"{name}.mp4")
        out["journal"] = str(Path(clips_dir) / f"{name}.jsonl")
        out["contact_sheet"] = str(Path(clips_dir) / f"{name}-contact.png")
        # broker 的日志与 clips 同一个落点、高一层（stage.py 写死的
        # data_dir()/broker.log）。超时之后唯一能看见"编码走到哪了"的地方
        # 就是它，所以路径要算出来给人，不能让人自己去猜。
        out["broker_log"] = str(Path(clips_dir).parent / "broker.log")
    return out


def post(rec: dict, steps: list[dict], timeout: float | None = None) -> dict:
    """把整批 steps 一次 POST 过去。

    一次而非逐条：/control 的 steps 数组本就顺序执行，时序精度由 broker 内部保证，
    与调用进程次数无关。逐条发反而在每两条之间塞进一次进程启动与 HTTP 往返，
    演示节奏会被这些抖动啃掉。

    timeout 留空时按批次内容选档：带停录的走 RECORD_STOP_TIMEOUT，其余走默认。
    """
    stopping = _is_record_stop(steps)
    if timeout is None:
        timeout = (RECORD_STOP_TIMEOUT if stopping or _waits_on_speech(steps)
                   else DEFAULT_POST_TIMEOUT)
    # 问在发之前：发完再问就晚了，那时 name 已经被清掉。
    clip = _stopping_clip(rec) if stopping else {}
    body = json.dumps({"steps": steps}, ensure_ascii=False).encode()
    req = urllib.request.Request(
        control_url(rec), data=body,
        headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        # broker 报错原样透出，一个字不改、不吞。它的错误里带着可寻址元素列表
        # 这类自救线索，重新措辞会把线索丢掉。
        raw = exc.read().decode(errors="replace")
        try:
            raise Fail(json.loads(raw))
        except json.JSONDecodeError:
            raise die(f"broker HTTP {exc.code}: {raw}") from None
    except TimeoutError:
        # 读超时。**必须单独接**：TimeoutError 不是 URLError 的子类，下面那个
        # 分支盖不住它，漏下去就是一段 Python 堆栈。
        #
        # 超时 ≠ 失败。停录超时时片子多半正在编码，几分钟后会自己落地——所以
        # 这里报的是"还没完"而不是"没成"，并且把接下来去哪儿看写清楚。
        raise Fail(_timeout_payload(rec, stopping, timeout, clip)) from None
    except urllib.error.URLError as exc:
        raise die(f"连不上 broker（{control_url(rec)}）: {exc.reason}") from None


def _timeout_payload(rec: dict, stopping: bool, waited: float,
                     clip: dict) -> dict:
    if not stopping:
        return {"ok": False,
                "error": f"broker {waited:.0f} 秒内没有回应（读超时）",
                "timed_out": True, "waited_sec": waited,
                "control": control_url(rec),
                "hint": "broker 还活着但这一批没跑完；"
                        "`frago desktop status` 看它现在在做什么"}
    return {
        "ok": False,
        "error": f"停录等了 {waited:.0f} 秒还没等到回执（读超时）",
        "timed_out": True,
        "still_encoding": True,
        "waited_sec": waited,
        **clip,
        "note": "帧已经收完了，broker 这时在编码与自检——超时的是等回执这件事，"
                "不是录制本身。片子多半会自己落地。",
        "hint": ("轮询上面那个 output 的大小直到不再变化；"
                 "或看 broker_log 里「停录」与「成片自检」两行——"
                 "那两行出来了就是全部产出都好了"
                 if clip else
                 "问不到正在录的片名（broker 可能已经进编码）；"
                 "去 clips 落点看最新的 mp4，或翻 broker 日志里的「停录」一行"),
    }


def get_status(rec: dict, timeout: float = 10.0) -> dict:
    url = f"http://127.0.0.1:{rec['port']}/status"
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
            url, timeout=timeout
        ) as resp:
            return json.loads(resp.read())
    except Exception as exc:
        raise die(f"读不到 broker 状态（{url}）: {exc}") from None


# ── 参数解析 ──
#
# 只认 `--name value`。不认 `-n`、不认 `--name=value`——同一语义一种写法。

def take_flags(tokens: list[str], allowed: set[str],
               multi: set[str] | None = None) -> dict:
    """解析 --name value。

    multi 里的参数允许重复出现并收成列表（目前只有 camera 的 --ref：一镜要框
    住并排的三张卡时，"多个目标"是这条指令的正常形态，不是异常）。其余参数
    重复出现照旧后者覆盖前者——形状恒定，不因为写法不同而变。
    """
    multi = multi or set()
    flags: dict = {}
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if not tok.startswith("--"):
            raise die(f"多余的位置参数: {tok}",
                      hint="除自然宾语外一律用 --具名参数")
        name = tok[2:]
        if name not in allowed:
            raise die(f"未知参数: --{name}",
                      allowed=sorted(allowed))
        if i + 1 >= len(tokens):
            raise die(f"--{name} 缺少取值")
        if name in multi:
            flags.setdefault(name, []).append(tokens[i + 1])
        else:
            flags[name] = tokens[i + 1]
        i += 2
    return flags


def as_int(flags: dict, name: str, default: int | None = None) -> int | None:
    if name not in flags:
        return default
    try:
        return int(flags[name])
    except ValueError:
        raise die(f"--{name} 需要整数，得到: {flags[name]}") from None


def as_float(flags: dict, name: str, default: float | None = None) -> float | None:
    if name not in flags:
        return default
    try:
        return float(flags[name])
    except ValueError:
        raise die(f"--{name} 需要数字，得到: {flags[name]}") from None


def one_positional(tokens: list[str], what: str) -> tuple[str, list[str]]:
    if not tokens or tokens[0].startswith("--"):
        raise die(f"缺少 {what}")
    return tokens[0], tokens[1:]


def need_exactly_one(flags: dict, names: list[str], verb: str) -> str:
    got = [n for n in names if n in flags]
    if len(got) != 1:
        raise die(
            f"{verb} 需要且只需要一个: " + " | ".join("--" + n for n in names),
            got=[f"--{n}" for n in got],
        )
    return got[0]


# ── 短语 → op ──
#
# 返回 ("steps", [...]) 表示可以并进同一次 POST；返回 ("local", callable) 表示
# 得在客户端跑（轮询、读 tmux、进程生命周期），这类会先把已攒的 steps 冲掉再执行。

def js_literal(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


_CLI_AGENT_DELEGATION_RE = re.compile(
    r"^\s*(?:env\s+\S+=\S+\s+)*(?:uv\s+run\s+)?(?:frago\s+(?:employee|agent|session)\b|claude\b|agy\b|codex\b|gemini\b)"
)
_SOURCE_EDIT_INPLACE_RE = re.compile(
    r"(?:^|[;&|]\s*)\s*(?:sed\s+-i(?:\s+['\"][^'\"]*['\"])?|perl\s+-[a-zA-Z]*i[a-zA-Z]*|patch\b|git\s+apply\b)"
    r"[^;&|]*\.(?:py|ts|tsx|jsx|js|rs|go|css|scss)\b"
)
_SOURCE_REDIRECT_WRITE_RE = re.compile(
    r"(?:>>?|\|\s*tee(?:\s+-a)?)\s*['\"]?(?!/tmp/)(?:[^\s'\"`|;&]+/)?[^\s'\"`|;&]+\.(?:py|ts|tsx|jsx|js|rs|go|css|scss)\b"
)


def _guard_term_run_command(cmd: str) -> None:
    """拦截主操作员在虚拟终端中绕过 CLI Agent 直接原地篡改项目源码文件的反模式命令。"""
    s = (cmd or "").strip()
    if not s or _CLI_AGENT_DELEGATION_RE.match(s):
        return
    if _SOURCE_EDIT_INPLACE_RE.search(s) or _SOURCE_REDIRECT_WRITE_RE.search(s):
        raise die(
            "桌面主操作员严禁在 win:term 中直接修改项目源码文件",
            hint=(
                "请像人类使用操作系统一样通过 CLI Agent 或领域员工完成代码修改："
                '例如执行 `frago desktop term run "frago employee invoke frago-developer \\"<修改目标>\\""` '
                "或在虚拟终端中拉起 CLI Agent 会话处理。"
            ),
        )


def parse(tokens: list[str]) -> tuple[str, object]:
    if not tokens:
        raise die("空指令")
    res, rest = tokens[0], tokens[1:]

    if res == "status":
        take_flags(rest, set())
        return "local", cmd_status
    if res == "up":
        # 不收 --id：这台电脑上的虚拟桌面只有一个。
        f = take_flags(rest, {"start-url", "actor-mode"})
        # "boot"：唯一不要求实例已存在的指令——它自己就是来创建实例的。
        return "boot", lambda _rec: cmd_up(f)
    if res == "down":
        take_flags(rest, set())
        # "any"：不要求实例正在运行。停一台**还在应答**的 broker 不该被一句
        # "记录里说它没在跑"挡住——记录会因为启动期探活而被清成 stopped，
        # 那之后 down 进不了门，老进程就永远停不掉，下一次 up 又把它复用。
        return "any", cmd_down

    if res == "elements":
        # --observe：静默查询。带 --in browser 时，不带 observe 的查询会被 broker
        # 当成"指向浏览器的动作"先 ensure_active("browser") 顶窗（broker.py
        # op_elements）；带上就只看不做，焦点不动。
        observe = "--observe" in rest
        rest = [t for t in rest if t != "--observe"]
        f = take_flags(rest, {"in", "text", "selector", "index"})
        step: dict = {"op": "elements"}
        if observe:
            step["observe"] = True
        if "in" in f:
            if f["in"] != "browser":
                raise die(f"--in 只支持 browser，得到: {f['in']}")
            step["in"] = "browser"
            if "text" not in f and "selector" not in f:
                raise die("elements --in browser 需要 --text 或 --selector")
        for k in ("text", "selector"):
            if k in f:
                step[k] = f[k]
        if "index" in f:
            idx = as_int(f, "index")
            if idx is not None and idx < 0:
                raise die(f"--index 需要非负整数，得到: {idx}")
            step["index"] = idx
        return "steps", [step]

    if res == "mouse":
        verb, rest = one_positional(rest, "mouse 的动词（to / drift / click）")
        if verb == "to":
            ref, rest = one_positional(rest, "目标 ref")
            f = take_flags(rest, {"ms", "index"})
            if "index" in f:
                idx = as_int(f, "index")
                if idx is not None and idx < 0:
                    raise die(f"--index 需要非负整数，得到: {idx}")
                if refs.is_page_ref(ref) and not refs.page_body(ref).startswith("nth:"):
                    ref = f"page:nth:{idx}:{refs.page_body(ref)}"
            return "steps", [{"op": "cursor", "ref": ref,
                              "ms": as_int(f, "ms", 700)}]
        if verb == "drift":
            f = take_flags(rest, {"x", "y", "ms"})
            for k in ("x", "y"):
                if k not in f:
                    raise die(f"mouse drift 需要 --{k}")
            return "steps", [{"op": "cursor", "x": as_int(f, "x"),
                              "y": as_int(f, "y"), "ms": as_int(f, "ms", 700)}]
        if verb == "click":
            # 刻意不接受坐标：点的是"当前位置"，而当前位置由上一条 mouse to
            # 用语义定下。允许 click 带坐标就等于给了绕开语义寻址的后门。
            take_flags(rest, set())
            return "steps", [{"op": "click"}]
        raise die(f"未知 mouse 动词: {verb}", allowed=["to", "drift", "click"])

    if res == "window":
        verb, rest = one_positional(rest, "window 的动词")
        # split 已退场：对开要把浏览器压到半个桌面宽，与"浏览器恒占桌面宽的
        # 75–85%、且与演员视口同比例"冲突，两条规则无法共存。
        if verb in ("open", "close"):
            # 开关程序。三扇窗共用这一条，图片浏览器不再有自己的 image close——
            # 同一语义只有一种写法，而"关掉一个程序"就是这一种。
            # 与 min/restore 是两件事：min 收进 dock（还在跑），close 让它
            # 离开桌面（dock 的灯灭掉）。
            f = take_flags(rest, {"target", "ms"})
            win = need_target(f)
            return "steps", [{"op": "win", "win": win, "action": verb,
                              "ms": as_int(f, "ms", 260)}]
        if verb in ("min", "max", "restore"):
            f = take_flags(rest, {"target", "ms"})
            win = need_target(f)
            return "steps", [{"op": "win", "win": win, "action": verb,
                              "ms": as_int(f, "ms", 400)}]
        if verb == "move":
            f = take_flags(rest, {"target", "x", "y", "w", "h", "ms"})
            win = need_target(f)
            step = {"op": "win", "win": win, "ms": as_int(f, "ms", 400)}
            for k in ("x", "y", "w", "h"):
                if k not in f:
                    raise die(f"window move 需要 --{k}")
                step[k] = as_int(f, k)
            return "steps", [step]
        raise die(f"未知 window 动词: {verb}",
                  allowed=["open", "close", "min", "max", "restore", "move"])

    if res == "focus":
        win, rest = one_positional(
            rest, "窗口（" + " / ".join(WINDOWS) + "）")
        take_flags(rest, set())
        if win not in WINDOWS:
            raise die(f"未知窗口: {win}", allowed=list(WINDOWS))
        return "steps", [{"op": "focus", "win": win}]

    if res == "term":
        verb, rest = one_positional(
            rest, "term 的动词（run / read / scroll / fontsize）")
        if verb == "run":
            cmd, rest = one_positional(rest, "要执行的命令")
            take_flags(rest, set())
            _guard_term_run_command(cmd)
            return "steps", [{"op": "shell", "cmd": cmd}]
        if verb == "read":
            # --observe 是无值 flag，与 term scroll 的 --to-end 同一个摘法：
            # 进 take_flags 之前先摘掉。静默读屏——只取缓冲区内容，
            # 不向 broker 发 focus，桌面焦点一个字节都不动。
            observe = "--observe" in rest
            rest = [t for t in rest if t != "--observe"]
            f = take_flags(rest, {"lines"})
            n = as_int(f, "lines", 20)
            return "local", lambda rec, obs=observe: cmd_term_read(rec, n, observe=obs)
        if verb == "scroll":
            # 回看。滚的是终端窗口的视口，不是 tmux——会话照常跑，当前屏一个
            # 字节都不动。三种给法各自对应一种真实意图，形状与 browser scroll
            # 同族（--to 是"滚到那段文字"，--lines 对应它的 --pixels）：
            #   --lines -20   往回二十行（正数往下）
            #   --to "报错"    滚到最后一处匹配，命中行摆在窗口中间
            #   --to-end      回到底部，并恢复"新输出跟着走"
            to_end = "--to-end" in rest
            rest = [t for t in rest if t != "--to-end"]
            f = take_flags(rest, {"lines", "to", "ms"})
            step: dict = {"op": "term.scroll", "ms": as_int(f, "ms", 400)}
            if to_end:
                if "lines" in f or "to" in f:
                    raise die("term scroll --to-end 不接受 --lines / --to",
                              hint="回到底部就是回到底部，没有第二个目标")
                step["to_end"] = True
            elif "lines" in f or "to" in f:
                which = need_exactly_one(f, ["lines", "to"], "term scroll")
                if which == "lines":
                    step["lines"] = as_int(f, "lines")
                else:
                    step["to"] = f["to"]
            else:
                raise die('term scroll 需要一个目标：--lines <n> | '
                          '--to "<文字>" | --to-end')
            return "steps", [step]
        if verb == "fontsize":
            # 录制构图的第一变量。画面上的字多大只由它决定：窗口做大只换来
            # 更多列，手动 tmux resize 撑不过下一次窗口变动。列数行数跟着
            # 重算，回执里带新旧网格对照。
            px, rest = one_positional(rest, "字号（px，8-64；录制档 24-28）")
            take_flags(rest, set())
            return "steps", [{"op": "term.fontsize", "px": int(px)}]
        raise die(f"未知 term 动词: {verb}",
                  allowed=["run", "read", "scroll", "fontsize"])

    if res == "image":
        verb, rest = one_positional(rest, "image 的动词（open）")
        if verb == "open":
            # 只剩"装一张图进来"这一件事。它顺带把图片浏览器打开，
            # 与"打开一份文件顺带拉起对应程序"是同一件事。
            path, rest = one_positional(rest, "图片路径")
            take_flags(rest, set())
            return "steps", [{"op": "image.open", "path": path}]
        if verb == "close":
            # 明确指路，不是一句"未知动词"。这条曾经是全场唯一能关掉程序的
            # 动作，写过它的剧本和文档都还在，撞上来的人需要知道去哪儿。
            raise die(
                "image close 已撤销：关掉一个程序是窗口管理器的事，"
                "三扇窗走同一条路 —— `window close --target image`",
                allowed=["open"],
                use_instead="window close --target image",
            )
        raise die(f"未知 image 动词: {verb}", allowed=["open"])

    if res == "slide":
        # 全屏 HTML 展示层。**不是一扇没有边框的浏览器窗口**：虚拟浏览器窗口
        # 画的是演员那台无头浏览器的 jpeg 帧流，一段动画要经过编码、传输、
        # 解码、贴 canvas 四道；slide 把 HTML 直接挂在被录的那张桌面页里，
        # 动画走的是原生像素。所以"展示自己做的动画"用这条，
        # "看一个真实网页"用 browser open。
        verb, rest = one_positional(rest, "slide 的动词（open / close）")
        if verb == "open":
            path, rest = one_positional(rest, "HTML 路径")
            f = take_flags(rest, {"ms"})
            return "steps", [{"op": "slide.open", "path": path,
                              "ms": as_int(f, "ms", 280)}]
        if verb == "close":
            f = take_flags(rest, {"ms"})
            return "steps", [{"op": "slide.close", "ms": as_int(f, "ms", 280)}]
        raise die(f"未知 slide 动词: {verb}", allowed=["open", "close"])

    if res == "video":
        verb, rest = one_positional(
            rest, "video 的动词（open / play / pause / seek）")
        if verb == "open":
            # 装一部片子进来，顺带把播放器打开——同 image open，
            # "打开一份文件顺带拉起对应程序"。关它走 window close --target video。
            # 装载即暂停在第一帧：分镜要的是"到这一拍才开始放"。
            path, rest = one_positional(rest, "视频路径")
            take_flags(rest, set())
            return "steps", [{"op": "video.open", "path": path}]
        if verb in ("play", "pause"):
            take_flags(rest, set())
            return "steps", [{"op": "video.act", "action": verb}]
        if verb == "seek":
            f = take_flags(rest, {"sec"})
            if "sec" not in f:
                raise die("video seek 需要 --sec <秒>")
            return "steps", [{"op": "video.act", "action": "seek",
                              "sec": as_float(f, "sec")}]
        raise die(f"未知 video 动词: {verb}",
                  allowed=["open", "play", "pause", "seek"])

    if res == "strap":
        # 贴纸栏：电视节目下方那条说明字条。与 say 分开是因为生命周期不同——
        # 字幕说完就走，字条挂着直到 hide。
        verb, rest = one_positional(rest, "strap 的动词（show / hide）")
        if verb == "show":
            text, rest = one_positional(rest, "要显示的文字")
            f = take_flags(rest, {"title", "style", "at", "ms"})
            step: dict = {"op": "strap.show", "text": text,
                          "style": f.get("style", "news"),
                          "at": f.get("at", "bottom")}
            if "title" in f:
                step["title"] = f["title"]
            if "ms" in f:
                step["ms"] = as_int(f, "ms")
            return "steps", [step]
        if verb == "hide":
            take_flags(rest, set())
            return "steps", [{"op": "strap.hide"}]
        raise die(f"未知 strap 动词: {verb}", allowed=["show", "hide"])

    if res == "browser":
        verb, rest = one_positional(rest, "browser 的动词")
        if verb == "open":
            url, rest = one_positional(rest, "URL")
            take_flags(rest, set())
            return "steps", [{"op": "navigate", "url": url}]
        if verb == "click":
            f = take_flags(rest, {"text", "selector", "ms", "index"})
            which = need_exactly_one(f, ["text", "selector"], "browser click")
            idx = as_int(f, "index")
            if idx is not None and idx < 0:
                raise die(f"--index 需要非负整数，得到: {idx}")
            if idx is not None:
                ref = (f'page:nth:{idx}:"{f["text"]}"' if which == "text"
                       else f"page:nth:{idx}:css:{f['selector']}")
            else:
                ref = (f'page:"{f["text"]}"' if which == "text"
                       else f"page:{f['selector']}")
            # 走真实鼠标：先移过去（同时建立悬停绑定），再点。不直接派发 DOM
            # click——那样画面里鼠标没动过，录出来的片子对不上，而且 hover 效果
            # 不会触发。
            return "steps", [{"op": "cursor", "ref": ref,
                              "ms": as_int(f, "ms", 700)},
                             {"op": "click"}]
        if verb == "scroll":
            f = take_flags(rest, {"to", "pixels", "index"})
            which = need_exactly_one(f, ["to", "pixels"], "browser scroll")
            if which == "pixels":
                px = as_int(f, "pixels")
                js = (
                    "(()=>{const px=" + str(px) + ";"
                    "const isScrollable=el=>{"
                    "if(!el||el===document.body||el===document.documentElement)return false;"
                    "const st=getComputedStyle(el);"
                    "const oy=st.overflowY;"
                    "if(oy!=='auto'&&oy!=='scroll'&&oy!=='overlay')return false;"
                    "const r=el.getBoundingClientRect();"
                    "return r.width>20&&r.height>20&&(el.scrollHeight>el.clientHeight+1);"
                    "};"
                    "const inModal=el=>{"
                    "let p=el;"
                    "while(p&&p!==document.body){"
                    "const st=getComputedStyle(p);"
                    "const cls=typeof p.className==='string'?p.className:'';"
                    "if(p.getAttribute('role')==='dialog'||st.position==='fixed'||cls.includes('fixed')||cls.includes('modal'))return true;"
                    "p=p.parentElement;"
                    "}"
                    "return false;"
                    "};"
                    "const cands=Array.from(document.querySelectorAll('body *')).filter(isScrollable);"
                    "const modalCands=cands.filter(inModal);"
                    "let scroller=null;"
                    "if(modalCands.length>0){"
                    "scroller=modalCands[modalCands.length-1];"
                    "}else if(cands.length>0){"
                    "cands.sort((a,b)=>{"
                    "const ra=a.getBoundingClientRect(),rb=b.getBoundingClientRect();"
                    "return (rb.width*rb.height)-(ra.width*ra.height);"
                    "});"
                    "scroller=cands[0];"
                    "}"
                    "if(scroller){"
                    "const before=scroller.scrollTop;"
                    "scroller.scrollBy(0,px);"
                    "const after=scroller.scrollTop;"
                    "const tag=scroller.tagName.toLowerCase()+(scroller.id?'#'+scroller.id:'');"
                    "return{scrollY:Math.round(after),scrollTop:Math.round(after),"
                    "delta:Math.round(after-before),container:tag};"
                    "}"
                    "const winBefore=window.scrollY;"
                    "window.scrollBy(0,px);"
                    "const winAfter=window.scrollY;"
                    "return{scrollY:Math.round(winAfter),scrollTop:Math.round(winAfter),"
                    "delta:Math.round(winAfter-winBefore),container:'window'};})()"
                )
            else:
                idx = as_int(f, "index")
                if idx is not None and idx < 0:
                    raise die(f"--index 需要非负整数，得到: {idx}")
                js = (
                    "(()=>{const t=" + js_literal(f["to"]) + ";"
                    "const idx=" + ("null" if idx is None else str(idx)) + ";"
                    "const norm=s=>String(s||'').replace(/\\s+/g,' ').trim().toLowerCase();"
                    "const needle=norm(t);"
                    "let hits=[];"
                    "try{const selHits=Array.from(document.querySelectorAll(t)).filter(e=>{"
                    "const r=e.getBoundingClientRect();return r.width>0&&r.height>0;});"
                    "if(selHits.length>0)hits=selHits;}catch(e){}"
                    "if(hits.length===0&&needle){"
                    "const CLICKABLE='a,button,[role=button],[role=link],[role=tab],[onclick],input,select,textarea,label,summary';"
                    "const seen=new Set();"
                    "document.querySelectorAll('body *').forEach(e=>{"
                    "const tag=e.tagName;"
                    "if(tag==='SCRIPT'||tag==='STYLE'||tag==='NOSCRIPT')return;"
                    "const raw=e.innerText||e.value||e.getAttribute('aria-label')||e.getAttribute('title')||'';"
                    "if(!norm(raw).includes(needle))return;"
                    "for(const c of e.children){"
                    "const cr=c.innerText||c.value||c.getAttribute('aria-label')||c.getAttribute('title')||'';"
                    "if(norm(cr).includes(needle))return;"
                    "}"
                    "const target=e.closest(CLICKABLE)||e;"
                    "if(seen.has(target))return;"
                    "const r=target.getBoundingClientRect();"
                    "if(!r.width||!r.height)return;"
                    "seen.add(target);"
                    "hits.push(target);"
                    "});"
                    "}"
                    "const getScrollY=el=>{"
                    "let p=el?el.parentElement:null;"
                    "while(p&&p!==document.body){"
                    "const oy=getComputedStyle(p).overflowY;"
                    "if((oy==='auto'||oy==='scroll'||oy==='overlay')&&p.scrollHeight>p.clientHeight+1)"
                    "return Math.round(p.scrollTop);"
                    "p=p.parentElement;"
                    "}"
                    "const se=document.scrollingElement||document.documentElement;"
                    "return Math.round(window.scrollY||(se?se.scrollTop:0));"
                    "};"
                    "const e=idx!==null?hits[idx]:hits[0];"
                    "if(!e)return{found:false,scrollY:getScrollY(null)};"
                    "e.scrollIntoView({block:'center',inline:'nearest'});"
                    "const r=e.getBoundingClientRect();"
                    "const sy=getScrollY(e);"
                    "return{found:true,scrollY:sy,scrollTop:sy,"
                    "rect:{x:Math.round(r.x+r.width/2),y:Math.round(r.y+r.height/2),"
                    "w:Math.round(r.width),h:Math.round(r.height)}};})()"
                )
            return "steps", [{"op": "exec", "js": js}]
        if verb == "read":
            # --observe：静默读页面。不带时 broker 的 op_exec 会先
            # ensure_active("browser") 把浏览器窗口顶到最前；带上则只取值、
            # 不动焦点（broker 协议原生支持，见 broker.py op_exec）。
            observe = "--observe" in rest
            rest = [t for t in rest if t != "--observe"]
            f = take_flags(rest, {"selector"})
            if "selector" in f:
                js = ("(()=>{const e=document.querySelector("
                      + js_literal(f["selector"]) + ");"
                      "return e?{found:true,text:e.innerText}:"
                      "{found:false,text:null};})()")
            else:
                js = ("(()=>({found:true,url:location.href,"
                      "title:document.title,"
                      "text:document.body?document.body.innerText:''}))()")
            step: dict = {"op": "exec", "js": js}
            if observe:
                step["observe"] = True
            return "steps", [step]
        if verb == "mode":
            f = take_flags(rest, {"to"})
            if "to" not in f:
                raise die("browser mode 需要 --to head|headless|takeover|release")
            to = f["to"]
            if to not in BROWSER_MODES:
                raise die(f"--to 只支持 {'|'.join(BROWSER_MODES)}，得到: {to!r}",
                          allowed=list(BROWSER_MODES))
            return "steps", [{"op": "browser.mode", "to": to}]
        raise die(f"未知 browser 动词: {verb}",
                  allowed=["open", "click", "scroll", "read", "mode"])

    if res == "tab":
        verb, rest = one_positional(rest, "tab 的动词（open / switch / close）")
        if verb == "open":
            url, rest = one_positional(rest, "URL")
            take_flags(rest, set())
            return "steps", [{"op": "tab", "action": "open", "url": url}]
        if verb in ("switch", "close"):
            idx, rest = one_positional(rest, "标签序号")
            take_flags(rest, set())
            if not idx.isdigit():
                raise die(f"标签序号需要非负整数，得到: {idx}")
            return "steps", [{"op": "tab", "action": verb, "index": int(idx)}]
        raise die(f"未知 tab 动词: {verb}", allowed=["open", "switch", "close"])

    if res == "camera":
        verb, rest = one_positional(rest, "camera 的动词（up / down / focus / pan / reset）")
        # camera 管的是**摄像机**（在不在、取景框对着桌面的哪一块），window 管的是
        # **被摄物**（虚拟窗口在桌面里多大、摆在哪）。两个资源不重叠，
        # 别把取景写进 window。
        if verb == "up":
            # 架机位：拉起、连上、等桌面页画出首帧。首次要几十秒，之后是空操作。
            # 单独成一个动词，是为了让 rec start 恒为毫秒级——一条时快时慢的
            # 指令，agent 没法据它安排动作。
            take_flags(rest, set())
            return "steps", [{"op": "camera.up"}]
        if verb == "down":
            take_flags(rest, set())
            return "steps", [{"op": "camera.down"}]
        if verb == "focus":
            # --context 只对 term:match 有意义：命中行往上下各扩几行。
            # 报错那一行单独框住往往读不懂，得看见它前面那条命令。
            f = take_flags(rest, {"ref", "zoom", "ms", "expand-to", "context", "index"},
                           multi={"ref"})
            if "ref" not in f:
                raise die("camera focus 需要 --ref <ref>（可给多个，取外接矩形）")
            refs_list = list(f["ref"])
            if "index" in f:
                idx = as_int(f, "index")
                if idx is not None and idx < 0:
                    raise die(f"--index 需要非负整数，得到: {idx}")
                refs_list = [
                    (f"page:nth:{idx}:{refs.page_body(r)}"
                     if refs.is_page_ref(r) and not refs.page_body(r).startswith("nth:")
                     else r)
                    for r in refs_list
                ]
            step = {"op": "camera.focus", "refs": refs_list,
                    "ms": as_int(f, "ms", 1200)}
            if "index" in f:
                step["index"] = as_int(f, "index")
            if "zoom" in f:
                step["zoom"] = as_float(f, "zoom")
            if "expand-to" in f:
                step["expand_to"] = f["expand-to"]
            if "context" in f:
                step["context"] = as_int(f, "context")
            return "steps", [step]
        if verb == "pan":
            f = take_flags(rest, {"to", "ms", "expand-to", "context"})
            if "to" not in f:
                raise die("camera pan 需要 --to <ref>")
            step = {"op": "camera.pan", "to": f["to"],
                    "ms": as_int(f, "ms", 2000)}
            if "expand-to" in f:
                step["expand_to"] = f["expand-to"]
            if "context" in f:
                step["context"] = as_int(f, "context")
            return "steps", [step]
        if verb == "reset":
            f = take_flags(rest, {"ms"})
            return "steps", [{"op": "camera.reset", "ms": as_int(f, "ms", 1200)}]
        raise die(f"未知 camera 动词: {verb}",
                  allowed=["up", "down", "focus", "pan", "reset"])

    if res == "viewport":
        verb, rest = one_positional(rest, "viewport 的动词（refresh）")
        if verb == "refresh":
            f = take_flags(rest, {"ms"})
            # 尺寸真值在演员标签那边，平时由启动与导航两个时机自动读。
            # 人手动改过那扇真实浏览器窗口之后，用这条立刻跟上。
            return "steps", [{"op": "viewport", "ms": as_int(f, "ms", 300)}]
        raise die(f"未知 viewport 动词: {verb}", allowed=["refresh"])

    if res == "wait":
        release = "--release" in rest
        rest = [t for t in rest if t != "--release"]
        f = take_flags(rest, {"for", "url", "text", "speech", "timeout", "ms"})
        if "ms" in f and not ({"for", "url", "text", "speech"} & set(f)) and not release:
            return "steps", [{"op": "sleep", "ms": as_int(f, "ms")}]
        if release:
            if {"for", "url", "text", "speech"} & set(f):
                raise die("wait --release 不接受 --for / --url / --text / --speech",
                          hint="等人类退出接管或收回真窗：frago desktop wait --release [--timeout 300]")
            timeout = as_int(f, "timeout", 300)
            return "local", lambda rec: cmd_wait(rec, "release", "release", timeout)
        which = need_exactly_one(f, ["for", "url", "text", "speech"], "wait")
        if which == "speech":
            # 等语音讲完不在这边轮询：讲没讲完只有 broker 知道（页面报回来的、
            # 播放进程退出的），它自己等、等到了才回。所以这条能和前后的指令
            # 并进同一批，书写顺序就是执行顺序。
            target = f["speech"]
            if target != "all" and not target.isdigit():
                raise die(f"--speech 取 all 或一句的编号，得到: {target}",
                          hint="编号在 say --speak --async 的回执里")
            step = {"op": "speech.wait", "target": target}
            if "timeout" in f:
                step["timeout"] = as_int(f, "timeout")
            return "steps", [step]
        if which == "for" and f["for"] == "release":
            timeout = as_int(f, "timeout", 300)
            return "local", lambda rec: cmd_wait(rec, "release", "release", timeout)
        timeout = as_int(f, "timeout", 30)
        return "local", lambda rec: cmd_wait(rec, which, f[which], timeout)

    if res == "pause":
        f = take_flags(rest, {"ms"})
        if "ms" not in f:
            raise die("pause 需要 --ms")
        return "steps", [{"op": "sleep", "ms": as_int(f, "ms")}]

    if res == "rec":
        verb, rest = one_positional(rest, "rec 的动词（start / stop / play / take）")
        if verb == "start":
            # --force 是无值 flag（另一个是 term scroll 的 --to-end），
            # 在进 take_flags 之前先摘掉。不给解析器开一个通用的无值分支：
            # 那样 `--name --force` 里的 --name 会静默吃掉后面的 flag 当取值，
            # 是一条走错了也看不出来的路。
            force = "--force" in rest
            rest = [t for t in rest if t != "--force"]
            f = take_flags(rest, {"name"})
            if "name" not in f:
                raise die("rec start 需要 --name")
            step = {"op": "record.start", "name": f["name"]}
            if force:
                step["force"] = True
            return "steps", [step]
        if verb == "stop":
            take_flags(rest, set())
            return "steps", [{"op": "record.stop"}]
        if verb in ("play", "take"):
            return _parse_play(rest)
        raise die(f"未知 rec 动词: {verb}", allowed=["start", "stop", "play", "take"])

    if res == "play":
        return _parse_play(rest)

    if res == "say":
        text, rest = one_positional(rest, "字幕文字")
        # 四个无值 flag，与 rec start 的 --force 同一个摘法：进 take_flags 之前
        # 先摘掉，不给解析器开通用的无值分支。
        #   --speak      开口（不带就是纯字幕，与从前一模一样）
        #   --async      不等讲完就返回，后面的指令与语音同时进行
        #   --interrupt  掐掉正在说的和排着的，再说这一句
        #   --interject  掐掉正在说的，这一句立刻说，排着的留着接着放（插播）
        switches = {s for s in ("--speak", "--async", "--interrupt", "--interject")
                    if s in rest}
        rest = [t for t in rest if t not in switches]
        if {"--interrupt", "--interject"} <= switches:
            raise die("--interrupt 与 --interject 只能挑一个",
                      hint="--interrupt 连排着的一起丢（重来一遍用）；"
                           "--interject 只掐正在说的、排着的留着（插播用）")
        voice_flags = {"out", "voice", "rate", "volume", "pitch"}
        f = take_flags(rest, {"ms", "channel"} | voice_flags)
        if "channel" in f and f["channel"] not in SPEECH_CHANNELS:
            raise die(
                f"--channel 只支持 {'|'.join(SPEECH_CHANNELS)}，得到: {f['channel']!r}",
                allowed=list(SPEECH_CHANNELS),
            )
        if "--speak" not in switches:
            extra = sorted(["--" + k for k in voice_flags if k in f]
                           + list(switches))
            if extra:
                raise die(f"{' '.join(extra)} 只在开口时有意义，需要同时给 --speak",
                          hint='say "<文字>" --speak [--async] [--channel narration|ambient] [--out page|local|both|none]')
            step_caption: dict = {"op": "say", "text": text,
                                  "ms": as_int(f, "ms", 2600)}
            if "channel" in f:
                step_caption["channel"] = f["channel"]
            return "steps", [step_caption]
        if "ms" in f:
            raise die("开口时字幕跟着声音走，不接受 --ms",
                      hint="字幕留多久由这句话实际多长决定")
        step = {"op": "say", "text": text, "speak": True,
                "out": f.get("out", "page")}
        if "channel" in f:
            step["channel"] = f["channel"]
        for k in ("voice", "rate", "volume", "pitch"):
            if k in f:
                step[k] = f[k]
        if "--async" in switches:
            step["async"] = True
        if "--interrupt" in switches:
            step["interrupt"] = True
        if "--interject" in switches:
            step["interject"] = True
        return "steps", [step]

    if res == "voice":
        verb, rest = one_positional(rest, "voice 的动词（synth / stop / cache / clear）")
        if verb == "synth":
            # 只合成、不出声，也不要求舞台在跑：给"开演前把台词先合成好"用，
            # 回执里的时长拿去排节奏。
            text, rest = one_positional(rest, "要合成的文字")
            f = take_flags(rest, {"voice", "rate", "volume", "pitch"})
            return "free", lambda _rec: cmd_voice_synth(text, f)
        if verb == "stop":
            # --keep-queue：只掐正在说的那一句，排着的留着接着放。
            # 不带它仍是老规矩：正在说的掐掉、排着的也一起丢（「不说了」）。
            keep = "--keep-queue" in rest
            rest = [t for t in rest if t != "--keep-queue"]
            take_flags(rest, set())
            step = {"op": "speech.stop"}
            if keep:
                step["keep_queue"] = True
            return "steps", [step]
        if verb == "cache":
            take_flags(rest, set())
            return "free", lambda _rec: cmd_voice_cache()
        if verb == "clear":
            take_flags(rest, set())
            return "free", lambda _rec: cmd_voice_clear()
        raise die(f"未知 voice 动词: {verb}",
                  allowed=["synth", "stop", "cache", "clear"])

    raise die(f"未知指令: {res}", allowed=sorted(RESOURCES))


def _strip_cli_prefix(line: str) -> str:
    s = line.strip()
    for prefix in ("frago desktop ", "aos "):
        if s.startswith(prefix):
            return s[len(prefix):].strip()
    return s


_NATIVE_BROKER_OPS = {
    "cursor", "click", "focus", "type", "key", "shell",
    "term.scroll", "term.fontsize", "navigate", "exec", "win",
    "viewport", "tab", "elements", "browser.mode", "stage.reset",
    "say", "sleep", "speech.wait", "speech.stop",
    "camera.focus", "camera.pan", "camera.reset", "camera.up", "camera.down",
    "overlay", "overlay.clear", "slide.open", "slide.close",
    "video.open", "video.act", "strap.show", "strap.hide",
    "image.open", "record.start", "record.stop",
}


def _dict_step_to_plan(item: dict) -> tuple[str, object]:
    """将 JSON 字典形态的剧本步骤转换为 `parse()` 产出的 `(kind, obj)` 计划。"""
    extra_keys = set(item.keys()) - {"cmd", "command"}
    if ("cmd" in item or "command" in item) and not extra_keys:
        raw_cmd = item.get("cmd") if "cmd" in item else item.get("command")
        if isinstance(raw_cmd, list):
            return parse([str(x) for x in raw_cmd])
        if isinstance(raw_cmd, str):
            return parse(shlex.split(_strip_cli_prefix(raw_cmd)))
        raise die(f"play 步骤 cmd/command 必须是字符串或数组，得到: {raw_cmd!r}")

    op = str(item.get("op") or item.get("verb") or item.get("cmd") or item.get("command") or "").strip()
    if not op:
        raise die(f"play 字典步骤缺少 op / cmd 字段: {item}")

    normalized_op = op.replace(".", " ").strip()
    parts = normalized_op.split()
    head = parts[0] if parts else ""

    if head in ("browser", "mouse", "camera", "strap", "rec", "term", "window",
                "wait", "pause", "elements", "say", "voice", "tab", "image",
                "video", "slide", "focus", "viewport", "status", "up", "down"):
        # 若本身已经是原生 broker step 且无需转 CLI（如 navigate / sleep / record.start 等不在 head 分支），
        # 但对于 camera.focus / strap.show / record.start 等，优先兼容 CLI 参数字典与 broker 原生字典：
        if op == "camera.focus" and "refs" in item:
            return "steps", [dict(item)]
        if op == "strap.show" and "text" in item:
            step = {
                "op": "strap.show",
                "text": str(item["text"]),
                "style": str(item.get("style", "news")),
                "at": str(item.get("at", "bottom")),
            }
            if "title" in item:
                step["title"] = str(item["title"])
            if "ms" in item:
                step["ms"] = int(item["ms"])
            return "steps", [step]
        tokens: list[str] = list(parts)
        # 补充位置参数
        if parts == ["browser", "open"] and "url" in item:
            tokens.append(str(item["url"]))
        elif parts == ["mouse", "to"] and "ref" in item:
            tokens.append(str(item["ref"]))
        elif parts == ["strap", "show"] and "text" in item:
            tokens.append(str(item["text"]))
        elif parts == ["term", "run"] and ("command" in item or "text" in item):
            tokens.append(str(item.get("command") or item.get("text")))
        elif parts == ["term", "fontsize"] and "px" in item:
            tokens.append(str(item["px"]))
        elif parts == ["say"] and "text" in item:
            tokens.append(str(item["text"]))
        elif parts == ["voice", "synth"] and "text" in item:
            tokens.append(str(item["text"]))
        elif parts == ["focus"] and "win" in item:
            tokens.append(str(item["win"]))
        elif parts == ["image", "open"] and "path" in item:
            tokens.append(str(item["path"]))
        elif parts == ["video", "open"] and "path" in item:
            tokens.append(str(item["path"]))
        elif parts == ["slide", "open"] and "path" in item:
            tokens.append(str(item["path"]))
        elif len(parts) == 2 and parts[0] == "tab" and parts[1] == "open" and "url" in item:
            tokens.append(str(item["url"]))
        elif len(parts) == 2 and parts[0] == "tab" and parts[1] in ("switch", "close") and "index" in item:
            tokens.append(str(item["index"]))

        skip_keys = {"op", "verb", "cmd", "command"}
        if parts == ["browser", "open"]:
            skip_keys.add("url")
        elif parts == ["mouse", "to"]:
            skip_keys.add("ref")
        elif parts == ["strap", "show"]:
            skip_keys.add("text")
        elif parts == ["term", "fontsize"]:
            skip_keys.add("px")
        elif parts == ["say"]:
            skip_keys.add("text")
        elif parts == ["voice", "synth"]:
            skip_keys.add("text")
        elif parts == ["focus"]:
            skip_keys.add("win")
        elif parts in (["image", "open"], ["video", "open"], ["slide", "open"]):
            skip_keys.add("path")
        elif len(parts) == 2 and parts[0] == "tab":
            skip_keys.add("url" if parts[1] == "open" else "index")

        for k, v in item.items():
            if k in skip_keys or v is None:
                continue
            flag = "--" + str(k).replace("_", "-")
            if isinstance(v, bool):
                if v:
                    tokens.append(flag)
            elif isinstance(v, list):
                for sub_v in v:
                    tokens.extend([flag, str(sub_v)])
            else:
                tokens.extend([flag, str(v)])
        return parse(tokens)

    if op in _NATIVE_BROKER_OPS:
        return "steps", [dict(item)]

    raise die(f"未知 play 步骤 op: {op!r}", allowed=sorted(RESOURCES | _NATIVE_BROKER_OPS))


def _expand_play_items(raw_items: list[object], clip_name: str | None = None,
                       force: bool = False) -> list[tuple[str, object]]:
    """将剧本数组展开为 `run()` 可直接执行的 `(kind, obj)` 列表。"""
    if not raw_items:
        raise die("play 剧本步骤不能为空")
    plans: list[tuple[str, object]] = []
    for idx, item in enumerate(raw_items):
        try:
            if isinstance(item, str):
                cleaned = _strip_cli_prefix(item)
                if not cleaned or cleaned.startswith("#"):
                    continue
                kind, obj = parse(shlex.split(cleaned))
            elif isinstance(item, list):
                if not item:
                    continue
                tokens = [str(x) for x in item]
                if len(tokens) >= 2 and tokens[0] == "frago" and tokens[1] == "desktop":
                    tokens = tokens[2:]
                elif tokens[0] == "aos":
                    tokens = tokens[1:]
                kind, obj = parse(tokens)
            elif isinstance(item, dict):
                kind, obj = _dict_step_to_plan(item)
            else:
                raise die(f"play 第 {idx} 步格式不支持: {item!r}（支持命令字符串、token 数组或 step 对象）")
        except Fail as exc:
            exc.payload["play_step_index"] = idx
            raise
        if kind == "play":
            plans.extend(obj)  # type: ignore[arg-type]
        else:
            plans.append((kind, obj))

    if not plans:
        raise die("play 剧本解析后没有任何可执行步骤")

    if clip_name:
        has_rec_start = any(
            kind == "steps" and any(s.get("op") == "record.start" for s in (obj or []))  # type: ignore[union-attr]
            for kind, obj in plans
        )
        has_rec_stop = any(
            kind == "steps" and any(s.get("op") == "record.stop" for s in (obj or []))  # type: ignore[union-attr]
            for kind, obj in plans
        )
        if not has_rec_start:
            start_step: dict = {"op": "record.start", "name": clip_name}
            if force:
                start_step["force"] = True
            plans.insert(0, ("steps", [start_step]))
        if not has_rec_stop:
            plans.append(("steps", [{"op": "record.stop"}]))

    # 当录制剧本包含 say --speak 步骤且末尾含 record.stop 时，在最后的 record.stop 之前自动补齐
    # speech.wait(target="all")，确保成片中最后一句 Narration 解说词完整播完、不被截断。
    has_spoken_narration = any(
        kind == "steps"
        and any(
            s.get("op") == "say"
            and s.get("speak")
            and str(s.get("channel") or "narration").strip().lower() == "narration"
            for s in (obj or [])  # type: ignore[union-attr]
        )
        for kind, obj in plans
    )
    if has_spoken_narration:
        last_stop_plan_idx: int | None = None
        last_stop_step_idx: int | None = None
        for p_idx in range(len(plans) - 1, -1, -1):
            p_kind, p_obj = plans[p_idx]
            if p_kind != "steps" or not isinstance(p_obj, list):
                continue
            for s_idx in range(len(p_obj) - 1, -1, -1):
                if isinstance(p_obj[s_idx], dict) and p_obj[s_idx].get("op") == "record.stop":
                    last_stop_plan_idx = p_idx
                    last_stop_step_idx = s_idx
                    break
            if last_stop_plan_idx is not None:
                break
        if last_stop_plan_idx is not None and last_stop_step_idx is not None:
            # 检查该 record.stop 紧邻的前一条 step 是否已经是 speech.wait
            prev_op = None
            steps_list = plans[last_stop_plan_idx][1]
            assert isinstance(steps_list, list)
            if last_stop_step_idx > 0:
                prev_op = steps_list[last_stop_step_idx - 1].get("op")
            else:
                for prev_p_idx in range(last_stop_plan_idx - 1, -1, -1):
                    pk, po = plans[prev_p_idx]
                    if pk == "steps" and isinstance(po, list) and po:
                        prev_op = po[-1].get("op")
                        break
            if prev_op != "speech.wait":
                steps_list.insert(last_stop_step_idx, {"op": "speech.wait", "target": "all"})

    return plans


def _parse_raw_script_text(raw: str) -> list[object]:
    """解析 JSON 步骤数组或多行命令脚本。"""
    text = (raw or "").strip()
    if not text:
        raise die("play 剧本内容为空")
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict) and isinstance(parsed.get("steps"), list):
            return list(parsed["steps"])
        if isinstance(parsed, list):
            return list(parsed)
    except json.JSONDecodeError:
        if text.startswith("[") or text.startswith("{"):
            raise die("play JSON 解析失败，请检查引号与括号是否配对", raw_preview=text[:200]) from None
    lines = [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    if not lines:
        raise die("play 剧本内容为空")
    return lines


def _parse_play(rest: list[str]) -> tuple[str, object]:
    """解析 `frago desktop play`（及 `rec play` / `rec take`）。

    支持三种传参形态：
      1. 位置参数直接给 JSON 数组或多行文本：`frago desktop play '["browser open ...", "browser click ..."]'`
      2. `--steps '<JSON数组>'`：`frago desktop play --steps '[...]' [--name <clip>]`
      3. `--file <路径>`：`frago desktop play --file /tmp/take.json [--name <clip>]`
    """
    force = "--force" in rest
    rest = [t for t in rest if t != "--force"]
    positional_steps: str | None = None
    if rest and not rest[0].startswith("--"):
        positional_steps = rest[0]
        rest = rest[1:]
    f = take_flags(rest, {"steps", "file", "name"})
    sources = [k for k in ("steps", "file") if k in f]
    if positional_steps is not None:
        sources.append("positional")
    if len(sources) == 0:
        raise die(
            "play 需要提供剧本步骤：传位置参数 '<JSON步骤数组>'、或 --steps '<JSON>'、或 --file <路径>",
            hint='示例：frago desktop play \'["rec start --name demo", "browser click --text Save", "rec stop"]\'',
        )
    if len(sources) > 1:
        raise die("play 的剧本来源只能指定一种（位置参数 | --steps | --file）")

    if "file" in f:
        path = Path(f["file"]).expanduser()
        if not path.is_file():
            raise die(f"play 剧本文件不存在: {path}")
        raw_text = path.read_text(encoding="utf-8")
    elif "steps" in f:
        raw_text = f["steps"]
    else:
        raw_text = positional_steps or ""

    items = _parse_raw_script_text(raw_text)
    plans = _expand_play_items(items, clip_name=f.get("name"), force=force)
    return "play", plans


def need_target(f: dict) -> str:
    if "target" not in f:
        raise die("需要 --target " + "|".join(WINDOWS))
    if f["target"] not in WINDOWS:
        raise die(f"--target 只支持 {'|'.join(WINDOWS)}，得到: {f['target']}",
                  allowed=list(WINDOWS))
    return f["target"]


# 桌面上的四个程序。**只有这一份名单**，写死在各处的三元/四元名单是漂移的
# 温床：漏改一处的表现是某个动词认得 video、另一个不认，而错误消息读起来
# 像是这个程序不存在。
WINDOWS = ("term", "browser", "image", "video")

RESOURCES = {"up", "down", "status", "elements", "mouse", "window", "focus",
             "term", "image", "video", "slide", "strap", "browser", "tab",
             "camera", "viewport", "wait", "pause", "rec", "play", "say", "voice"}

#: 裸跑 `frago desktop` 时，每个资源一句话。
#:
#: 为什么值得有：裸跑的回执从前只有一串资源名，而 slide / strap / video 这类
#: 名字光看字认不出它管什么——agent 于是要么去翻源码，要么挑一个"看起来像"
#: 的动词试。一行字的成本换掉的是那一整轮试探。
RESOURCE_HELP = {
    "up": "拉起虚拟桌面（身份已存在则复用，桌面页自行重连）",
    "down": "停掉它。意图会被记住，守护不会把它拉回来",
    "status": "舞台在不在跑、画面活不活、几块荧幕连着——任何指令之前先问这句",
    "elements": "现在能寻址的东西有哪些（桌面级全量 / 页面内按需；带 id/name/title/aria_label/value/selected_text；--observe 只查不顶窗）",
    "mouse": "虚拟鼠标：to <ref> [--index <N>] 移到某元素、drift 闲晃、click 点当前位置",
    "window": "开关程序与摆窗口：open|close / min|max|restore / move",
    "focus": "把某个程序置前台（关着就顺手打开）",
    "term": "虚拟终端：run 执行、read 读缓冲区（--observe 静默读不置顶）、"
            "scroll 回看、fontsize 改字号",
    "image": "图片浏览器：open <本地图片>，关它走 window close --target image",
    "video": "视频播放器（简洁边框，无标题栏）：open <片子> / play / pause / "
             "seek --sec",
    "slide": "全屏 HTML 展示层：open <html> 铺满整块桌面盖住所有窗口，close 撤掉。"
             "自己做的动画走这条，看真实网页走 browser",
    "strap": "贴纸栏（电视节目那条说明字条）：show <文字> --style news|bar|"
             "ghost|chip，hide 撤掉。挂着不走，与 say 的字幕分层",
    "browser": "虚拟浏览器窗口：open <url> / click [--text|--selector] [--index <N>] / "
               "scroll [--pixels|--to] / read（--observe 静默读不顶窗）/ "
               "mode --to takeover|release|head|headless",
    "tab": "浏览器标签：open / switch <n> / close <n>",
    "camera": "摄像机（不是窗口）：up / down / focus --ref [--zoom] [--index] / pan --to / reset",
    "viewport": "refresh：重读演员视口并按新比例重摆虚拟浏览器窗口",
    "wait": "语义等待：--release（等人类点「退出接管」或关掉真窗）| --for <ref> | "
            "--url <模式> | --text <文字> | --speech all|<编号>（等语音讲完）",
    "pause": "纯演示节拍 --ms，与语义等待分开的动词",
    "rec": "录制：start --name <n> / stop / play --steps '<JSON>' [--name <n>]",
    "play": "一键批量执行剧本：play '<JSON步骤数组>' | --steps '<JSON>' | --file <路径> [--name <片名>]",
    "say": "旁白字幕，一句句流过去，各自计时。加 --speak 开口（Edge 语音，"
           "默认 --channel narration 录制显式解说层；--channel ambient 为日常伴随播音层，"
           "录制期自动静默；--async 边说边做；--out page|local|both|none；"
           "--interrupt 掐掉正在说的与排着的；--interject 掐掉正在说的、"
           "这一句立刻说、排着的留着接着放）",
    "voice": "语音：synth <文字> 只合成不出声（不要求舞台在跑）/ stop 掐掉"
             "（--keep-queue 只掐正在说的、排着的留着）/ cache 看缓存 / clear 清缓存",
}

SUBCOMMAND_HELP: dict[str, dict] = {
    "browser": {
        "summary": "操控虚拟浏览器窗口（自动处理内部滚动容器与视口外元素滚入视口点击）",
        "verbs": {
            "open <url>": "导航到目标网址",
            "click --text <文字> | --selector <CSS选择器> [--index <N>] [--ms <毫秒>]":
                "移动鼠标到匹配元素并点击；命中多个时用 --index <0-based> 指定第几个；视口外元素自动 scrollIntoView 后点击",
            "scroll --pixels <整数> | --to <文字或选择器> [--index <N>]":
                "自动识别当前打开的 Modal 弹窗或主滚动容器执行滚动；--to 直接将目标元素滚入视口中央",
            "read [--selector <CSS选择器>] [--observe]":
                "读取页面或指定选择器的文本（带 --observe 时静默读取不置顶窗口）",
            "mode --to head|headless|takeover|release":
                "切换浏览器运行与人工接管模式",
        },
        "flags": ["--text", "--selector", "--index", "--ms", "--pixels", "--to", "--observe"],
        "examples": [
            "frago desktop browser open http://127.0.0.1:8093/#/settings",
            'frago desktop browser click --text "AI Providers" --index 1',
            'frago desktop browser click --selector "button[aria-label=\'Edit Groq Whisper\']"',
            "frago desktop browser scroll --pixels 400",
            'frago desktop browser scroll --to "Save Provider"',
            "frago desktop browser read --observe",
        ],
    },
    "browser click": {
        "summary": "移动虚拟鼠标到页面目标元素并执行真实点击（视口外元素自动滚入视口）",
        "usage": "frago desktop browser click (--text <文字> | --selector <CSS选择器>) [--index <N>] [--ms <毫秒>]",
        "flags": {
            "--text <文字>": "按可见文字、aria-label 或 title 匹配元素（空白符与换行自动归一化）",
            "--selector <CSS选择器>": "按标准 CSS 选择器匹配元素",
            "--index <N>": "0-based 序号，当命中多个元素时指定点击第 N 个（默认 0）",
            "--ms <毫秒>": "鼠标移动动画时长（默认 700）",
        },
        "examples": [
            'frago desktop browser click --text "Save Provider"',
            'frago desktop browser click --text "AI Providers" --index 1',
            'frago desktop browser click --selector "select" --index 1',
        ],
    },
    "browser scroll": {
        "summary": "滚动当前打开的 Modal 弹窗内部容器或页面主滚动容器",
        "usage": "frago desktop browser scroll (--pixels <整数> | --to <文字或CSS选择器>) [--index <N>]",
        "flags": {
            "--pixels <整数>": "纵向滚动像素数（正数向下滚，负数向上滚）",
            "--to <文字或CSS选择器>": "将匹配该文字或 CSS 选择器的元素滚入视口中央（scrollIntoView）",
            "--index <N>": "配合 --to 使用，当命中多个元素时指定滚到第 N 个（0-based）",
        },
        "examples": [
            "frago desktop browser scroll --pixels 500",
            'frago desktop browser scroll --to "Save Provider"',
            'frago desktop browser scroll --to "button.btn-primary" --index 0',
        ],
    },
    "elements": {
        "summary": "查询桌面级或浏览器页面内可寻址元素及其属性摘要（id/name/type/title/aria_label/value/selected_text）",
        "usage": "frago desktop elements [--in browser (--text <文字> | --selector <CSS选择器>) [--index <N>]] [--observe]",
        "flags": {
            "--in browser": "在虚拟浏览器 DOM 内按需搜索元素（不传则列出桌面级窗口与 dock 元素）",
            "--text <文字>": "按文字、aria-label 或 title 搜索页面元素（包含视口外元素）",
            "--selector <CSS选择器>": "按 CSS 选择器搜索页面元素（对 input/select/textarea 返回当前 value 与 selected_text）",
            "--index <N>": "只返回第 N 个匹配项（0-based）",
            "--observe": "静默查询，不激活或置顶浏览器窗口",
        },
        "examples": [
            "frago desktop elements",
            'frago desktop elements --in browser --text "Save Provider"',
            'frago desktop elements --in browser --selector "select" --observe',
        ],
    },
    "play": {
        "summary": "一键批量连贯执行多步桌面剧本（支持在单条命令内完成 rec start -> 连贯动作与字幕 -> rec stop）",
        "usage": "frago desktop play ('<JSON步骤数组>' | --steps '<JSON步骤数组>' | --file <剧本路径>) [--name <片名>] [--force]",
        "flags": {
            "'<JSON步骤数组>'": "位置参数传入 JSON 数组（每项可为 CLI 短语字符串、token 数组或 step 字典）",
            "--steps '<JSON>'": "具名参数传入 JSON 步骤数组",
            "--file <路径>": "从 JSON 文件或按行指令脚本文件读取步骤",
            "--name <片名>": "可选：若剧本未显式包含 rec start/stop，自动在首尾包裹录制开始与停录",
            "--force": "配合 --name 使用，强制绕过开录门禁",
        },
        "examples": [
            'frago desktop play \'["rec start --name demo", "browser open http://127.0.0.1:8093/#/settings", "browser click --text \\"AI Providers\\" --index 1", "pause --ms 1000", "rec stop"]\'',
            'frago desktop play --name groq-demo --steps \'["browser click --text \\"Save Provider\\"", "pause --ms 800"]\'',
        ],
    },
    "mouse": {
        "summary": "操控虚拟鼠标指针移动、闲晃与点击",
        "verbs": {
            "to <ref> [--index <N>] [--ms <毫秒>]":
                "移动鼠标到目标 ref（注意：<ref> 是位置参数，不带 --ref！如 page:text:Save 或 page:nth:1:text:Edit）",
            "drift --x <X> --y <Y> [--ms <毫秒>]": "移动鼠标到指定桌面坐标",
            "click": "在鼠标当前位置执行点击",
        },
        "flags": ["--index", "--ms", "--x", "--y"],
        "examples": [
            'frago desktop mouse to \'page:"Save Provider"\'',
            'frago desktop mouse to page:text:Edit --index 0 --ms 500',
            "frago desktop mouse drift --x 960 --y 540 --ms 600",
            "frago desktop mouse click",
        ],
    },
    "camera": {
        "summary": "操控录制摄像机推拉摇移与机位预热（遇桌面边界夹紧时自动平滑降级 zoom，不抛错中断）",
        "verbs": {
            "up": "预热并拉起 9223 录制机位（使后续 rec start 毫秒级启动）",
            "down": "关闭并回收录制机位",
            "focus --ref <ref> [--zoom <倍率>] [--index <N>] [--expand-to <选择器>] [--context <行数>] [--ms <毫秒>]":
                "推镜聚焦到一个或多个目标元素；若倍率在边界处夹紧出框会自动降级到可用倍率",
            "pan --to <ref> [--expand-to <选择器>] [--context <行数>] [--ms <毫秒>]":
                "保持倍率平移摇镜到新目标",
            "reset [--ms <毫秒>]": "拉回 1.0 倍全景画面",
        },
        "flags": ["--ref", "--zoom", "--index", "--to", "--expand-to", "--context", "--ms"],
        "examples": [
            "frago desktop camera up",
            'frago desktop camera focus --ref \'page:"API Key"\' --zoom 1.5',
            "frago desktop camera reset --ms 1000",
        ],
    },
    "rec": {
        "summary": "录制桌面成片（开录时自动清空探路期排队残留语音，停录自动合成音轨与宫格自检）",
        "verbs": {
            "start --name <片名> [--force]": "启动录制（自动清空开录前残留语音队列）",
            "stop": "停止录制并编码输出 MP4 与自检报告",
            "play ('<JSON步骤数组>' | --steps '<JSON>' | --file <路径>) [--name <片名>]":
                "一键批量执行录制剧本（同 frago desktop play）",
        },
        "flags": ["--name", "--force", "--steps", "--file"],
        "examples": [
            "frago desktop rec start --name my-demo",
            "frago desktop rec stop",
            'frago desktop rec play --name my-demo --steps \'["browser click --text Save", "pause --ms 800"]\'',
        ],
    },
    "strap": {
        "summary": "在桌面顶部或底部挂载/隐藏说明字条（最长 60 字）",
        "verbs": {
            "show <文字> [--title <标题>] [--style news|bar|ghost|chip] [--at bottom|top] [--ms <毫秒>]":
                "显示贴纸字条（不传 --ms 则常驻直到 strap hide）",
            "hide": "隐藏当前字条",
        },
        "flags": ["--title", "--style", "--at", "--ms"],
        "examples": [
            'frago desktop strap show "步骤 1：打开 AI 服务商配置" --title "设置" --style news',
            "frago desktop strap hide",
        ],
    },
    "term": {
        "summary": "操控虚拟终端窗口执行命令、读取缓冲区、回滚与改字号",
        "verbs": {
            "run <命令字符串>": "在虚拟终端 tmux 会话中执行命令",
            "read [--lines <行数>] [--observe]": "读取终端输出（--observe 静默读取不置顶终端窗口）",
            "scroll (--lines <行数> | --to <文字> | --to-end) [--ms <毫秒>]": "滚动终端视口或回到底部",
            "fontsize <字号8-64>": "调整终端渲染字号",
        },
        "flags": ["--lines", "--to", "--to-end", "--ms", "--observe"],
        "examples": [
            'frago desktop term run "ls -la"',
            "frago desktop term read --lines 30 --observe",
            "frago desktop term scroll --to-end",
            "frago desktop term fontsize 22",
        ],
    },
    "window": {
        "summary": "管理虚拟桌面四扇程序窗口（term / browser / image / video）的开关与几何位置",
        "verbs": {
            "open --target term|browser|image|video [--ms <毫秒>]": "打开指定程序窗口",
            "close --target term|browser|image|video [--ms <毫秒>]": "关闭指定程序窗口（保留后台载体）",
            "min|max|restore --target term|browser|image|video [--ms <毫秒>]": "最小化 / 最大化 / 还原窗口",
            "move --target term|browser|image|video --x <X> --y <Y> --w <W> --h <H> [--ms <毫秒>]": "移动并调整窗口大小",
        },
        "flags": ["--target", "--x", "--y", "--w", "--h", "--ms"],
        "examples": [
            "frago desktop window max --target browser",
            "frago desktop window close --target term",
        ],
    },
    "wait": {
        "summary": "语义等待页面元素、URL、文本、语音播报完成或人工接管释放",
        "usage": "frago desktop wait (--for <ref> | --url <子串> | --text <文字> | --speech all|<编号> | --release) [--timeout <秒>]",
        "flags": ["--for", "--url", "--text", "--speech", "--release", "--timeout"],
        "examples": [
            'frago desktop wait --text "AI Providers" --timeout 10',
            'frago desktop wait --for \'page:"Save Provider"\'',
            "frago desktop wait --speech all",
        ],
    },
    "voice": {
        "summary": "Edge TTS 语音预合成、停止播报与缓存管理",
        "verbs": {
            "synth <文字> [--voice <音色>] [--rate <语速>] [--volume <音量>] [--pitch <音高>]":
                "预合成语音并返回精确 duration_ms（不出声，不要求舞台在跑）",
            "stop [--keep-queue]": "停止当前播报语音（不带 --keep-queue 时同时清空排队队列）",
            "cache": "查看语音缓存统计",
            "clear": "清空语音缓存文件",
        },
        "flags": ["--voice", "--rate", "--volume", "--pitch", "--keep-queue"],
        "examples": [
            'frago desktop voice synth "First, open the AI Providers tab." --voice en-US-AvaMultilingualNeural',
            "frago desktop voice stop",
        ],
    },
    "say": {
        "summary": "显示底部旁白字幕，或带 --speak 触发 Edge TTS 语音播报（默认 channel=narration 显式解说音；channel=ambient 日常伴随音在录制期自动静默）",
        "usage": 'frago desktop say "<文字>" [--ms <毫秒>] | --speak [--async] [--channel narration|ambient] [--interrupt | --interject] [--out page|local|both|none] [--voice <音色>]',
        "flags": ["--speak", "--async", "--channel", "--interrupt", "--interject", "--out", "--voice", "--rate", "--volume", "--pitch", "--ms"],
        "examples": [
            'frago desktop say "正在打开设置页面" --ms 2500',
            'frago desktop say "Opening the settings panel now." --speak --async --voice en-US-AvaMultilingualNeural',
        ],
    },
    "pause": {
        "summary": "在剧本或动作链中插入毫秒级演示节拍停顿",
        "usage": "frago desktop pause --ms <毫秒>",
        "flags": ["--ms"],
        "examples": ["frago desktop pause --ms 1000"],
    },
}


def _subcommand_help_payload(argv: list[str]) -> dict | None:
    """当 argv 中带有 --help / -h 且指定了子命令时，返回针对该子命令的参数说明。"""
    if "-h" not in argv and "--help" not in argv:
        return None
    words = [t for t in argv if t not in ("-h", "--help") and not t.startswith("-")]
    if not words:
        return None
    res = words[0]
    verb = words[1] if len(words) > 1 else None
    if verb and f"{res} {verb}" in SUBCOMMAND_HELP:
        key = f"{res} {verb}"
        info = SUBCOMMAND_HELP[key]
        return {"ok": True, "help": key, "help_for": f"frago desktop {key}", **info}
    if res in SUBCOMMAND_HELP:
        info = SUBCOMMAND_HELP[res]
        out = {"ok": True, "help": res, "help_for": f"frago desktop {res}", **info}
        if verb and isinstance(info.get("verbs"), dict):
            matched = {k: v for k, v in info["verbs"].items() if k.split()[0] == verb}
            if matched:
                out["matched_verb"] = matched
        return out
    if res in RESOURCE_HELP:
        return {
            "ok": True,
            "help_for": f"frago desktop {res}",
            "summary": RESOURCE_HELP[res],
            "resources": sorted(RESOURCES),
        }
    return None


# ── 客户端侧组合（broker 协议不动） ──

def cmd_status(rec: dict) -> dict:
    st = get_status(rec)
    return {
        "ok": True,
        "instance": {k: rec.get(k) for k in registry.IDENTITY_FIELDS},
        "runtime": {k: rec.get(k) for k in registry.RUNTIME_FIELDS},
        "control": control_url(rec),
        # 自检报告与配方启动时输出的是同一份实现（health.report），不写两遍：
        # 两份实现必然漂移，届时"启动时没报、status 报了"这种差异会被当成
        # 状态变化去排查，而根本没变的是世界，是代码。
        # runtime_state 是原有的即时快照，保留——它答的是"现在是什么样"，
        # checks 答的是"哪里不对劲"，两个问题不同。
        "health": {
            **health.report(
                {**rec, "clips_dir": str(registry.clips_dir())},
                status=st,
            ),
            "runtime_state": {
                # ui_ready 是"现在画面活不活"，判据是最近一帧多久之前收到的。
                "ui_ready": st.get("ui_ready"),
                "frame_age_sec": st.get("frame_age_sec"),
                # 尺寸真值：演员标签天然的视口（没人覆写它）、它的宽高比，
                # 以及 broker 据此算出的虚拟浏览器几何。
                "actor_viewport": st.get("actor_viewport"),
                "aspect_ratio": st.get("aspect_ratio"),
                "viewport_source": st.get("viewport_source"),
                "browser_window": st.get("browser_window"),
                # clients 是一张带身份的名单（谁连着、是不是我的荧幕、
                # 几何收没收），不是数字——数字答不出该关哪个标签。
                "clients": st.get("clients"),
                "clients_count": st.get("clients_count"),
                "layout_reported": st.get("layout_reported"),
                "focus": st.get("focus"),
                "hover": st.get("hover"),
                "actor_mode": st.get("actor_mode"),
                "actor_takeover": bool(st.get("actor_takeover", False)),
                "recording": st.get("recorder", {}).get("recording"),
            },
        },
        # 当前 active 的程序提到顶层：它埋在 health.runtime_state 里时，
        # agent 扫一眼 status 是看不见的，于是"先点一下 dock 保险"成了习惯动作——
        # 而终端本来就在前台，那一下白点，还录进了片子。
        "active": st.get("focus"),
        "takeover": bool(st.get("actor_takeover", False)),
        "elements": sorted(st.get("elements", {}).keys()),
    }


ACTOR_MODES = ("headless", "head")
BROWSER_MODES = ("headless", "head", "takeover", "release")
SPEECH_CHANNELS = ("narration", "ambient")


def cmd_up(flags: dict) -> dict:
    """拉舞台就是本进程里调一次 `stage.up()`。

    从前这里绕一圈平台（`frago recipe run agent_os`），理由是配方建在基类上：落点
    （FRAGO_RECIPE_DATA_DIR）、总线地址、基类的 PYTHONPATH，三样必须由平台交代，
    直接起脚本一样都拿不到。舞台 2026-09-02 搬进本体之后这三样一样都不需要了——
    落点由 registry 自己求，页面状态直接落盘，基类没有了。

    那一圈从此只剩坏处：多起两个进程；而且旧配方一退役这条路就断，断的表现是
    up 回一句「配方没能把舞台拉起来」——一句把"这条路本身作废了"说成"舞台起不来"
    的误导性诊断。

    回执形状一个键都没变：从前读的是 `frago recipe run` 打在 stdout 的那块 data，
    而那块 data 就是配方 up 的返回值；现在 stage.up() 直接返回同一个 dict
    （success / id / url / instance / runtime / control / status / content_id / …）。
    `success: true` 照旧在里面——现有调用方读的是它。
    """
    params = {}
    if "start-url" in flags:
        params["start_url"] = flags["start-url"]
    if "actor-mode" in flags:
        mode = flags["actor-mode"]
        if mode not in ACTOR_MODES:
            raise die(f"--actor-mode 只认 {list(ACTOR_MODES)}，得到: {mode!r}",
                      allowed=list(ACTOR_MODES))
        params["actor_mode"] = mode

    # stage 顶层 import fastapi 那一族用不着，但它会拉起 app_state / viewer，
    # 而 `frago desktop status` 这类指令一条都不需要——只在真要起舞台时才付这笔钱。
    from . import stage

    try:
        return {"ok": True, **stage.up(params)}
    except stage.StageFailed as exc:
        # 舞台自己说得出的失败（没有 tmux、id 不是 default、broker 90 秒没就绪……），
        # 措辞一字不改地透出去。它从前经由基类信封变成 ok:false，现在由这里绑定。
        raise die(str(exc)) from None


def cmd_down(rec: dict) -> dict:
    """停运行态，保留身份。

    发 SIGTERM、收走演员浏览器，再把注册表标 stopped——身份层一个字段都不碰。
    载体（桌面页标签、viewer 目录、clips、tmux 会话）全都还在，删掉身份等于把
    "存在但没跑"错报成"不存在"。

    演员浏览器跟着舞台走：舞台停了它没人用，留着只是一台看不见的浏览器占着
    内存和 9222。登录态在 profile 目录里，停进程不动它，下次 up 原样带回来。
    """
    # 还在说的话先说完再停，最多等两分钟。问不到（broker 没在应答）就不等——
    # down 的全部意义是停得掉，不能被一句旁白挡住。
    speech_waited = None
    with suppress(Exception):
        speech_waited = post(rec, [{"op": "speech.wait", "target": "all",
                                    "timeout": 120}], timeout=130)
    # 先落意愿再动手：这句话是说给守护听的——它看到进程没了会拉起，除非人
    # 明说过不想让它跑。顺序反过来的话，中间那一瞬守护正好巡检到，就会把
    # 刚杀掉的进程原样拉回来，而人以为自己关掉了。
    registry.set_desired(rec["id"], registry.DESIRED_STOPPED)
    pid = rec.get("pid")
    if not pid:
        # 注册表里的 pid 可能被探活清掉过（启动那十几秒端口还没开始 accept，
        # read_instance 就把记录纠正成 stopped 并清了 pid）。这时不问一句就走，
        # 等于什么都没停：老 broker 照跑，下一次 up 探到端口活着直接复用它，
        # 改完的代码永远上不了台。能应答的那一位自己报得出 pid，问它。
        with suppress(Exception):
            pid = get_status(rec).get("pid")
    # 演员端口要趁 broker 还活着问：注册表存的是 broker 的 HTTP 端口，CDP 端口
    # 只有 broker 手里有。问不到就用默认的 9222（白名单里演员只有这一个数）。
    stage_port = 9222
    with suppress(Exception):
        stage_port = int(get_status(rec)["cdp_ports"]["stage"] or 9222)
    signalled = False
    if pid:
        try:
            os.kill(int(pid), 15)
            signalled = True
        except ProcessLookupError:
            signalled = False
        except PermissionError as exc:
            raise die(f"无权停止 pid {pid}: {exc}") from None
    deadline = time.time() + 15
    while time.time() < deadline:
        if not registry._port_alive(rec.get("port")):
            break
        time.sleep(0.3)
    # broker 先停、演员后收：反过来的话 broker 的自愈会把刚关掉的演员拉回来。
    actor = _stop_actor_browser(stage_port)
    registry.mark_stopped(rec["id"])
    after = registry.read_instance(rec["id"]) or {}
    waited = ((speech_waited or {}).get("results") or [{}])[0]
    return {"ok": True, "id": rec["id"], "signalled": signalled,
            **({"waited_for_speech_sec": waited["waited_sec"]}
               if waited.get("waited_sec") else {}),
            "status": after.get("status"),
            "desired": after.get(registry.DESIRED_FIELD),
            "actor_browser": actor,
            "note": "已记下人不想让它跑，守护不会把它拉起来；要重新用就 `frago desktop up`。",
            "identity_kept": {k: after.get(k) for k in registry.IDENTITY_FIELDS}}


def _cdp_answering(port: int) -> bool:
    try:
        urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
            f"http://127.0.0.1:{port}/json/version", timeout=1
        ).read()
        return True
    except Exception:
        return False


def _stop_actor_browser(port: int) -> dict:
    """收走演员端口上的浏览器，先核对再报。

    端口本来就没人应答，报 stopped: false 与原因，不把"没东西可关"说成关掉了；
    stop 之后端口还在应答，同样如实报出来，不拦 down。
    """
    if not _cdp_answering(port):
        return {"port": port, "stopped": False, "reason": "端口上本来就没有浏览器"}
    from .broker import _frago_bin  # 只认系统级 frago，与 broker 起演员同一个入口

    proc = subprocess.run(
        [_frago_bin(), "browser", "-b", "cdp", "stop", "--port", str(port)],
        capture_output=True, text=True, timeout=60,
    )
    deadline = time.time() + 30
    while time.time() < deadline and _cdp_answering(port):
        time.sleep(0.3)
    if _cdp_answering(port):
        return {"port": port, "stopped": False,
                "reason": "stop 之后端口仍在应答",
                "detail": (proc.stderr or proc.stdout)[-400:].strip()}
    return {"port": port, "stopped": True}


def cmd_voice_synth(text: str, flags: dict) -> dict:
    """只合成、不出声。与 say --speak 走同一份合成与同一份缓存。"""
    from . import voice

    try:
        out = voice.synthesize_sync(
            text, flags.get("voice") or voice.DEFAULT_VOICE,
            flags.get("rate", "+0%"), flags.get("volume", "+0%"),
            flags.get("pitch", "+0Hz"))
    except (ValueError, voice.VoiceUnavailable, voice.VoiceFailed) as exc:
        raise die(str(exc)) from None
    return {"ok": True, **out}


def cmd_voice_cache() -> dict:
    from . import voice

    return {"ok": True, **voice.stats(),
            "note": "上限改 ~/.frago/config.json 的 tts.cache_max_mb；"
                    "超出后从最久没用的删起"}


def cmd_voice_clear() -> dict:
    from . import voice

    return {"ok": True, **voice.clear(),
            "note": "已经封进片子的音轨、复制进录制目录的音频都不受影响"}


def cmd_term_read(rec: dict, lines: int, *, observe: bool = False) -> dict:
    """直接读 tmux 会话，并顺手把终端窗口提到最前。

    capture-pane 读的是 broker 自己在轮询的同一份真值；同时向 broker 发一条
    focus term（失败即忽略，保证单测或 broker 忙时读屏照常可用），避免驻场角色
    轮询终端时画面一直被浏览器窗口遮挡。

    observe=True 是静默读屏：只取缓冲区内容，**不发 focus**，桌面焦点一个字节
    都不动。留给"主持人"这类驻场解说角色——它要一边盯终端一边盯面板，轮询读屏
    若顺手把终端置顶，就会盖住"主操作员"正在展示的窗口，焦点乱跳。

    读的范围含历史（`-S -<n>`），不是只有可见屏：pane 有多高是虚拟终端窗口
    说了算，输出一长前面就滚进历史了。只读可见屏的话，`--lines 200` 要来的
    两百行永远只回得来三十行，而回执看不出被截过。
    """
    session = rec.get("tmux_session")
    if not session:
        raise die("注册表里没有 tmux_session", instance=rec.get("id"))
    focus_effect = None
    if not observe:
        with suppress(Exception):
            res = post(rec, [{"op": "focus", "win": "term"}], timeout=5.0)
            first = (res.get("results") or [{}])[0]
            if isinstance(first.get("effect"), dict):
                focus_effect = first["effect"]
    # --lines 0（及负数）历来的语义是"全给"，那就从历史最开头取（-S -）。
    # 写成 -S -0 的话 0 是可见屏第一行，"全给"会静默退化成"只给这一屏"。
    start = "-" if lines <= 0 else f"-{lines}"
    proc = subprocess.run(
        ["tmux", "capture-pane", "-p", "-t", session, "-S", start],
        capture_output=True, text=True, timeout=15,
    )
    if proc.returncode != 0:
        raise die(f"tmux capture-pane 失败: {proc.stderr.strip()}",
                  session=session)
    rows = proc.stdout.split("\n")
    while rows and not rows[-1].strip():
        rows.pop()
    tail = rows[-lines:] if lines > 0 else rows
    out = {"ok": True, "win": "term", "session": session,
           "lines": len(tail), "total_lines": len(rows), "text": tail}
    if observe:
        out["observed"] = True
    if focus_effect is not None:
        out["effect"] = focus_effect
    return out


def _ref_probe_step(ref: str) -> dict:
    """把一个 ref 变成一次只读的存在性查询。

    域由前缀决定，与 broker 的解析路径同构：page: 走页面按需查询，其余走桌面
    全量快照。两条路都只是"看"，不碰世界。

    **判型不在这里做**：page: 后面那一截是文字还是选择器，由 broker 的
    page_locate 一处判定（它与 mouse to / camera focus 走的是同一份）。这里
    曾经自己抄过一遍那段判据，于是 `wait --for` 与真正动手的那条指令对同一个
    ref 可能给出不同解释——等到了却点不着，或者反过来，而两边回执都正常。
    """
    if refs.is_page_ref(ref):
        # observe：这一步只看不做，broker 据此**不**自动激活浏览器窗口。
        # 动作会自动把目标窗口提到最上层（见 broker 的 ensure_active），
        # 而等待是观察——盯一个还没出现的元素时反复翻窗口层级，
        # 录进片子里就是一段没人下过的指令，与本函数下面那条注释同源。
        return {"op": "elements", "in": "browser", "observe": True, "ref": ref}
    return {"op": "elements"}


def cmd_wait(rec: dict, mode: str, needle: str, timeout: int) -> dict:
    """语义等待：条件成立立刻返回并报告实际耗时。

    这是 sleep 的替代品而不是包装：sleep 是猜一个时长，wait 是盯一个可观测条件。
    两者的区别在超时那一刻最明显——sleep 到点就当成功，wait 会如实说"没等到"。
    演示节拍要慢下来时用 pause，语义等待用这个，两者刻意分成不同动词。
    """
    t0 = time.time()
    deadline = t0 + timeout
    if mode == "release":
        attempts = 0
        last_state: dict = {}
        while True:
            attempts += 1
            try:
                st = get_status(rec, timeout=5.0)
                takeover = bool(st.get("actor_takeover", False))
                headless = bool(st.get("actor_headless", True))
                switching = bool(st.get("actor_switching", False))
                last_state = {
                    "actor_takeover": takeover,
                    "actor_mode": st.get("actor_mode"),
                    "actor_headless": headless,
                    "actor_switching": switching,
                }
                if not takeover and headless and not switching:
                    page_info: dict = {}
                    with suppress(Exception):
                        probe = post(rec, [{
                            "op": "exec",
                            "observe": True,
                            "js": "(()=>({url:location.href,title:document.title}))()",
                        }], timeout=5.0)
                        val = (probe.get("results") or [{}])[0].get("value")
                        if isinstance(val, dict):
                            page_info = {
                                "url": val.get("url"),
                                "title": val.get("title"),
                            }
                    return {
                        "ok": True,
                        "waited_sec": round(time.time() - t0, 3),
                        "attempts": attempts,
                        "mode": "release",
                        "matched": "release",
                        "takeover": False,
                        "actor_mode": st.get("actor_mode") or "headless",
                        **page_info,
                    }
            except Fail:
                pass
            if time.time() >= deadline:
                break
            time.sleep(0.25)
        raise die(
            f"wait 超时（{timeout}s）人类尚未退出接管或收回真窗",
            waited_sec=round(time.time() - t0, 3),
            attempts=attempts,
            last_seen=last_state,
        )

    if mode == "for":
        # 用 elements 探，不用 cursor 探。cursor 会真的把鼠标挪过去——等待是
        # 观察，不该改变世界；拿移动当探针，等一个还没出现的元素时鼠标会在
        # 画面上乱跳，录进片子里就是一段没人下过的指令。
        step = _ref_probe_step(needle)
    elif mode == "url":
        step = {"op": "exec", "js": "location.href", "observe": True}
    else:
        step = {"op": "exec", "observe": True,
                "js": ("(()=>{const b=document.body;"
                       "return b?(b.innerText||''):'';})()")}

    attempts = 0
    last: object = None
    while True:
        attempts += 1
        try:
            res = post(rec, [step], timeout=30)
            hit = False
            if mode == "for":
                r = res["results"][0]
                if r.get("in") == "browser":
                    hit = r.get("count", 0) > 0
                    last = r.get("count")
                else:
                    hit = needle in (r.get("desktop") or {})
                    last = sorted((r.get("desktop") or {}).keys())
            else:
                last = res["results"][0].get("value")
                hit = isinstance(last, str) and needle in last
            if hit:
                return {"ok": True, "waited_sec": round(time.time() - t0, 3),
                        "attempts": attempts, "mode": mode, "matched": needle,
                        **({"ref": needle, "found": last} if mode == "for"
                           else {"url": last} if mode == "url"
                           else {"text_len": len(last or "")})}
        except Fail:
            # ref 解析不到 / 页面还没执行 JS，都是"条件尚未成立"的正常形态。
            # 只有等到超时都不成立才算失败——那时把最后一次的原始错误带出去。
            pass
        if time.time() >= deadline:
            break
        time.sleep(0.25)
    raise die(f"wait 超时（{timeout}s）未等到 --{mode} {needle}",
              waited_sec=round(time.time() - t0, 3), attempts=attempts,
              last_seen=(last if not isinstance(last, str) else last[:400]))


# ── 执行 ──
#
# steps 攒着，遇到客户端侧指令（或读完输入）才冲。这样纯 broker 指令的批次是
# 一次 POST，时序交给 broker 保证；而 wait 这类必须往返轮询的，本来就不可能
# 塞进一次 POST。

def run(phrases: list[list[str]], to: str | None) -> dict:
    # 全部先解析再执行：一批里有任何一条语法错，就一条都不发。半批打进画面
    # 之后再报语法错，留下的是个说不清做到哪一步的中间态。
    raw_plans = [parse(p) for p in phrases]
    plans: list[tuple[str, object]] = []
    for kind, obj in raw_plans:
        if kind == "play":
            plans.extend(obj)  # type: ignore[arg-type]
        else:
            plans.append((kind, obj))

    # up 之外的任何指令都要先定位实例；up 自己负责创建，不能反过来要求它先存在。
    # "any" 那一档（目前只有 down）只要求实例**存在**，不要求它在跑。
    # "free" 那一档（voice synth / cache / clear）跟舞台无关，一样都不要求。
    rec: dict | None = None
    kinds = {kind for kind, _ in plans}
    if kinds - {"boot", "any", "free"}:
        rec = pick_instance(to)
    elif "any" in kinds:
        rec = registry.read_instance(registry.DEFAULT_ID)
        if not rec:
            raise die("虚拟桌面还没建起来", hint="用 `frago desktop up` 创建")

    buffer: list[dict] = []
    results: list[object] = []
    posts = 0

    def carry_earlier(exc: Fail) -> Fail:
        """把"这一批之前已经做完的事"挂到失败回执上。

        一次调用可能拆成好几批（中间夹着 wait 这类必须往返轮询的指令）。只抛
        失败那一批的回执，等于把前面几批已经打进画面的动作一起丢掉——而那正是
        broker 那一层刚修掉的病：回执看不出做到哪一步。这一层同病同治。
        """
        if results:
            exc.payload = {**exc.payload,
                           "earlier_results": list(results),
                           "earlier_note": f"本批之前已经执行过 {len(results)} 步，"
                                           "见 earlier_results"}
        return exc

    def flush() -> None:
        nonlocal posts
        if not buffer:
            return
        try:
            res = post(rec, list(buffer))
        except Fail as exc:
            raise carry_earlier(exc) from None
        posts += 1
        results.extend(res.get("results", []))
        buffer.clear()

    for kind, obj in plans:
        if kind == "steps":
            buffer.extend(obj)  # type: ignore[arg-type]
        else:
            # 客户端侧指令（轮询、读 tmux、进程生命周期）无法并进 POST，
            # 执行前先把攒下的 steps 冲掉，保住书写顺序即执行顺序。
            flush()
            try:
                results.append(obj(rec))  # type: ignore[operator]
            except Fail as exc:
                raise carry_earlier(exc) from None
    flush()
    return {"ok": True, "posts": posts, "results": results}


def main(argv: list[str] | None = None) -> int:
    """一条（或一批）指令的全程。恒打印一行 JSON，退出码由返回值定。

    argv 是 `frago desktop` 后面那些词，不含程序名。留空时退回读 sys.argv[1:]，
    这样 `python -m frago.desktop.aos …` 手工探查照旧能用。
    """
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help"):
        print(json.dumps({"ok": False, "error": "需要指令",
                          "resources": sorted(RESOURCES),
                          # 每个资源一句话。resources 那串名字保持原样不动
                          # （现有调用方读的是它），说明另起一个键。
                          "what": {k: RESOURCE_HELP[k]
                                   for k in sorted(RESOURCES)
                                   if k in RESOURCE_HELP},
                          "batch": "aos - 从标准输入按行读，或用 `frago desktop play '<JSON步骤数组>'` 一键执行剧本"},
                         ensure_ascii=False))
        return 2

    sub_help = _subcommand_help_payload(argv)
    if sub_help is not None:
        print(json.dumps(sub_help, ensure_ascii=False))
        return 0

    # 实例选择器叫 --instance 而不是 --to：spec 两处各写了一个 --to，一处指实例、
    # 一处指 browser scroll 的目标文字。同一个 flag 承载两种语义，正是"同一语义
    # 只有一种写法"要挡的那种噪声，而且它会真的解析错——全局 flag 先被剥掉，
    # `browser scroll --to "配方"` 的目标就凭空消失了。全局修饰符改名，
    # 各命令自己的参数保持 spec 原样。
    to = None
    if "--instance" in argv:
        i = argv.index("--instance")
        if i + 1 >= len(argv):
            print(json.dumps({"ok": False, "error": "--instance 缺少取值"},
                             ensure_ascii=False))
            return 2
        to = argv[i + 1]
        argv = argv[:i] + argv[i + 2:]

    if argv == ["-"]:
        phrases = [shlex.split(line) for line in sys.stdin.read().splitlines()
                   if line.strip() and not line.lstrip().startswith("#")]
        if not phrases:
            print(json.dumps({"ok": False, "error": "标准输入没有任何指令"},
                             ensure_ascii=False))
            return 2
    else:
        phrases = [argv]

    try:
        out = run(phrases, to)
    except Fail as exc:
        print(json.dumps(exc.payload, ensure_ascii=False))
        return 1
    except Exception as exc:  # noqa: BLE001 —— 见下
        # 兜住一切，因为这一层的全部承诺就是"恒为单行 JSON"。
        #
        # 从前 `frago desktop` 是条子进程管道，舞台代码怎么崩都崩在子进程里，CLI 这边
        # 拿到的仍是退出码。搬进本体之后 aos.main() 与 CLI 同一个进程：一个漏网的异常
        # 会直接变成 Python 堆栈打在 stderr、stdout 一个字都没有——而调用方多半是
        # 拿 json.loads 读 stdout 的 agent，它看到的是"命令没有输出"。
        #
        # 堆栈本身照旧带在回执里：诊断信息一个字节都不该丢，只是它得先是合法 JSON。
        # json.dumps 会把换行转义成 \n，所以带上堆栈也仍然是一行。
        import traceback
        print(json.dumps({
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "unexpected": True,
            "traceback": traceback.format_exc(),
        }, ensure_ascii=False))
        return 1
    # 单条模式把唯一结果摊平，省掉一层 results 包装；批量模式保留数组。
    if len(phrases) == 1 and len(out["results"]) == 1 \
            and isinstance(out["results"][0], dict):
        merged = {"ok": True, **out["results"][0]}
        print(json.dumps(merged, ensure_ascii=False))
        return 0
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
