/* desktop stage —— 只读显示器。所有画面变化只来自 broker 消息。 */
(function () {
  "use strict";

  function resolveBrokerWs(preferred) {
    try {
      var isLocal = location.hostname === "127.0.0.1" || location.hostname === "localhost";
      var isLivePath = location.pathname.indexOf("/live/desktop") === 0;
      if (!isLocal || isLivePath) {
        return (location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/live/stream";
      }
    } catch (e) {}
    return preferred || "ws://127.0.0.1:8770/stream";
  }

  // contentId / instanceId 由 config.json 下发，是这块荧幕的归属证明。
  // 端口不属于身份，任何一个旧实例遗留的标签都连得上后来的 broker，
  // 所以每次握手都要自报家门，由 broker 判断该不该收下这块荧幕的几何。
  var CONFIG = {
    brokerWs: resolveBrokerWs("ws://127.0.0.1:8770/stream"),
    desktop: { w: 1920, h: 1080 },
    contentId: null,
    instanceId: null
  };

  // dock 距屏幕底边的留白，与 style.css 里 #dock 的 bottom 保持一致。
  var DOCK_MARGIN = 10;

  // 这块荧幕是不是录制机位。机位与人那块荧幕打开的是同一个地址，页面自己分不
  // 出来，所以由 broker 在机位加载之前注入。机位不放声音、不露「启用声音」按钮：
  // 它是无头的，没有扬声器；按钮一露出来就被录进片子。
  var ROLE = window.__FRAGO_ROLE__ === "camera" ? "camera" : "screen";

  // 桌面上的四个程序。**只有这一份名单**：写死三元/四元的地方每多一处，
  // 下一扇窗进来就要挨个改一遍，而漏掉的那一处会在画面上静静失效
  // （窗口画出来了却不可寻址，或者关掉了 dock 的灯还亮着）。
  var WINS = ["term", "browser", "image", "video"];

  var els = {};
  var state = {
    ws: null,
    wsOpen: false,
    focus: "term",
    // 窗口 MRU 层级栈（越靠前 z-index 越高）。避免非焦点的三扇窗全部掉回同一个
    // z-index: 100 后按 DOM 固定顺序叠放，导致刚看过不久的窗口瞬移到最底层。
    zOrder: ["term", "browser", "image", "video"],
    // 桌面坐标系下的窗口几何（win 消息的目标值，layout 上报以此为准）
    geom: {
      term: { x: 40, y: 70, w: 900, h: 920 },
      browser: { x: 960, y: 70, w: 920, h: 920 },
      image: { x: 760, y: 250, w: 480, h: 360 },
      video: { x: 560, y: 220, w: 800, h: 450 }
    },
    viewport: null,       // 舞台视口尺寸，hello 时下发
    pendingFrame: null,   // 只保留最新一帧待绘
    drawing: false,
    firstFrameSent: false,
    // 连上之后到 broker 把整份现状补发完之间，这块荧幕手上还是出厂状态，
    // 这期间一个字都不许往回报（见 sendLayout）。
    syncing: true,
    captionTimer: null,
    appNames: { term: "Terminal", browser: "Chrome", image: "Preview",
                video: "Player" },
    minimized: { term: false, browser: false, image: false, video: false },
    // <video> 上一次 play() 被浏览器拒绝的理由。必须留着并随 layout 报上去：
    // 自动播放被拦下时页面一声不吭，画面停在第一帧，而指令回执写着"已开播"。
    videoError: null,
    prevGeom: {},          // min/max 前的几何，restore 用
    // 程序在不在桌面上。与 minimized 是两件事：收起的程序还在跑（dock 亮着灯、
    // 窗口飞进了 dock），关掉的程序不在了（灯灭、窗口不存在）。两者共用一个
    // 标志的话，画面上就分不出"收起来了"和"退出了"，而这正是要能演出来的区别。
    // 图片浏览器与播放器开机不在桌面上——它们是被 image open / video open
    // 叫起来的。
    open: { term: true, browser: true, image: false, video: false },
    // 终端缓冲区：历史 + 当前屏，broker 按增量推过来，这里存着并画出来。
    // base 是"broker 已经从头部丢掉多少行"，lines 的下标加上它才是缓冲区行号，
    // 两边靠这个数对齐。stuck = 视口贴着底：贴底时新输出跟着走（真实终端就是
    // 这样），人一往回滚就松开，否则回看到一半会被新输出拽回底部。
    term: { base: 0, lines: [], stuck: true, top: 0 },
    // 浏览器人工接管与真实窗口过检状态
    takeover: false,
    actorHeadless: true,
    actorSwitching: false,
    actorModeError: null,
    // 顶部工具条双向同步状态 & 动态操作员 Agent 选择
    selectedAgent: null,
    narrationMode: "broadcast",
    narrationFromParent: false,
    narratorMuted: false,
    soundUnlocked: false,
    fpsLimit: 30,
    lastFrameDrawAt: 0,
    frameThrottleTimer: null,
    customResolution: false,
    viewApp: "all",
    // 宿主容器显隐与断线重连退避状态
    hostVisible: true,
    reconnectAttempts: 0,
    reconnectTimer: null
  };

  function notifyParentState(patch) {
    try {
      if (window.parent && window.parent !== window && ROLE !== "camera") {
        var payload = { type: "frago:desktop-state" };
        for (var k in patch) {
          if (Object.prototype.hasOwnProperty.call(patch, k)) {
            payload[k] = patch[k];
          }
        }
        window.parent.postMessage(payload, "*");
      }
    } catch (e) {}
  }

  function $(id) { return document.getElementById(id); }

  /* ── 舞台可见性与重绘休眠控制 ──
     录制机位（ROLE === "camera"）跑在无头浏览器里，恒视为可见，绝不停帧；
     普通荧幕在标签页最小化（document.hidden）、WebUI 切去其它页面（外层槽位
     hidden 导致 innerWidth/innerHeight 为 0，或父页发来显隐通知）时视为不可见。
     动态桌布与底部扫描灯只在「舞台已连上 broker 且页面当前可见」时逐帧重绘；
     一旦 desktop down（!state.wsOpen）或切离页面，立即停下 requestAnimationFrame
     循环，避免后台全速空转计算三维噪声与触发全屏高斯模糊合成。 */
  function isStageVisible() {
    if (ROLE === "camera") return true;
    if (!state.hostVisible) return false;
    if (typeof document !== "undefined" && document.hidden) return false;
    if (!window.innerWidth || !window.innerHeight) return false;
    return true;
  }

  function shouldAnimateStage() {
    return !!(state.wsOpen && isStageVisible());
  }

  function wakeStageLoops() {
    if (els.wakeWallpaper) els.wakeWallpaper();
    if (els.wakeScanline) els.wakeScanline();
  }

  // 窗口元素按名字取。三扇窗共用同一套定位/焦点/收展逻辑，写死 term/browser
  // 三元会让第三扇窗进来时每个函数都要改一遍，且漏一处就在画面上静静失效。
  function winEl(win) {
    return { term: els.winTerm, browser: els.winBrowser, image: els.winImage,
             video: els.winVideo }[win];
  }
  function dockEl(win) {
    return { term: els.dockTerm, browser: els.dockBrowser, image: els.dockImage,
             video: els.dockVideo }[win];
  }
  // 播放器恒为 0：它没有标题栏，内容区就是整扇窗口。这不是"忘了量"——
  // 见 style.css 里 .win-video 那段，简洁边框是这扇窗口的设计。
  function winHeaderH(win) {
    return { term: els.termHeaderH, browser: els.browserHeaderH,
             image: els.imageHeaderH, video: 0 }[win];
  }

  /* ── 底座：缩放适配 ── */
  function fitStage() {
    var dw = CONFIG.desktop.w, dh = CONFIG.desktop.h;
    els.stage.style.width = dw + "px";
    els.stage.style.height = dh + "px";
    // 在 WebUI 切去其它页面（如 sessions）期间，iframe 视口宽高为 0；
    // 保持上一次有效缩放比，别把 scale 算成 0。
    if (!window.innerWidth || !window.innerHeight) return;
    var scale = Math.min(window.innerWidth / dw, window.innerHeight / dh);
    els.stage.style.transform =
      "translate(-50%, -50%) scale(" + scale + ")";
  }

  /* ── 时钟 ── */
  function tickClock() {
    if (!isStageVisible() && els.clock && els.clock.textContent !== "--:--") return;
    var d = new Date();
    var days = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"];
    var hh = String(d.getHours()).padStart(2, "0");
    var mm = String(d.getMinutes()).padStart(2, "0");
    els.clock.textContent = days[d.getDay()] + " " + hh + ":" + mm;
  }

  /* ── 窗口几何与焦点 ── */

  // 浏览器窗口的几何不再由这里决定：broker 读演员标签天然的视口，按它的宽高比
  // 算出这扇窗该多大，然后当成一条普通的 win 消息发下来，这里照单执行。
  // 曾经反过来——窗口是主、视口是从，broker 把演员视口覆写成窗口内容区的尺寸；
  // 那份覆写会被导航、刷新、debugger 重附着悄悄抹掉，于是要重放、要对账帧尺寸。
  // 现在没有覆写，也就没有可丢的东西。这块荧幕是纯显示器。

  function applyGeom(win, g, ms) {
    var el = winEl(win);
    var dur = (typeof ms === "number" ? ms : 300) + "ms";
    el.style.transitionDuration = dur;
    el.style.left = g.x + "px";
    el.style.top = g.y + "px";
    el.style.width = g.w + "px";
    el.style.height = g.h + "px";
    if (win === "browser") trackFit(typeof ms === "number" ? ms : 300);
  }

  // win 可以是 null：桌面上一个程序都没开着时就是这个状态，菜单栏退回 Finder，
  // 三扇窗口谁也不在前台。不接受 null 的话，关掉最后一个程序会让菜单栏一直
  // 挂着那个已经不存在的程序名。
  function applyFocus(win, order) {
    if (win && !state.open[win]) openWin(win, 0);  // 点名一个关掉的程序 = 启动它
    if (win && state.minimized[win]) restoreWin(win); // 点名一个收起的窗口 = 召回它
    state.focus = win;
    if (Array.isArray(order) && order.length) {
      var nextOrder = order.filter(function (w) { return WINS.indexOf(w) >= 0; });
      WINS.forEach(function (w) {
        if (nextOrder.indexOf(w) < 0) nextOrder.push(w);
      });
      state.zOrder = nextOrder;
    } else if (win && WINS.indexOf(win) >= 0) {
      state.zOrder = [win].concat(state.zOrder.filter(function (w) { return w !== win; }));
    }
    WINS.forEach(function (w) {
      var el = winEl(w);
      var idx = state.zOrder.indexOf(w);
      var z = (win === w) ? 200 : (190 - (idx >= 0 ? idx : WINS.indexOf(w)));
      el.classList.toggle("focused", win === w);
      el.style.zIndex = String(z);
      dockEl(w).classList.toggle("active", win === w);
    });
    els.mbApp.textContent = win ? (state.appNames[win] || win) : "Finder";
  }

  /* ── layout 上报：内容区矩形（桌面坐标），broker 靠它换算点击坐标 ── */
  function contentRect(win) {
    // 关掉的和收起的窗口都不占桌面：上报零矩形，点击永远落不进去
    if (!state.open[win] || state.minimized[win]) {
      return { x: -9999, y: -9999, w: 0, h: 0 };
    }
    var g = state.geom[win];
    var headerH = winHeaderH(win);
    return { x: g.x, y: g.y + headerH, w: g.w, h: g.h - headerH };
  }

  /* ── 可寻址元素快照 ──
     桌面级元素总共几十个，每次几何变化连同 layout 全量上报。全量优于按需：
     省掉一次往返，并让"现在能点什么"零成本可查。
     矩形一律折算成桌面坐标，与 windows 字段同一坐标系。 */

  // 窗口内子元素：走 offset 链取"布局位置"而非 getBoundingClientRect。
  // 后者在 CSS 补间进行中返回的是动画途中的值，而 layout 是紧接着 applyGeom
  // 发出的——那一刻窗口还停在旧位置，报上去的矩形会整体偏移一个动画的距离。
  // offset 链配合 state.geom 的目标值，报的始终是"落定后的位置"。
  function offsetIn(el, root) {
    var x = 0, y = 0, n = el;
    while (n && n !== root) { x += n.offsetLeft; y += n.offsetTop; n = n.offsetParent; }
    return { x: x, y: y };
  }

  function winChildRect(win, el) {
    if (!el || !state.open[win] || state.minimized[win]) return null;
    var root = winEl(win), g = state.geom[win];
    var o = offsetIn(el, root);
    if (!el.offsetWidth || !el.offsetHeight) return null;
    return { x: g.x + o.x, y: g.y + o.y, w: el.offsetWidth, h: el.offsetHeight };
  }

  // dock 从不参与窗口补间，直接量屏幕矩形再除以舞台缩放即可。
  function screenRect(el) {
    if (!el) return null;
    var r = el.getBoundingClientRect();
    var s = els.stage.getBoundingClientRect();
    var scale = s.width / CONFIG.desktop.w;
    if (!r.width || !r.height || !scale) return null;
    return {
      x: Math.round((r.left - s.left) / scale),
      y: Math.round((r.top - s.top) / scale),
      w: Math.round(r.width / scale),
      h: Math.round(r.height / scale)
    };
  }

  function collectElements() {
    var out = {};
    function put(ref, rect) { if (rect) out[ref] = rect; }
    WINS.forEach(function (w) { put("dock:" + w, screenRect(dockEl(w))); });
    WINS.forEach(function (win) {
      // 关掉的和收起的窗口都不在桌面上，不可寻址
      if (!state.open[win] || state.minimized[win]) return;
      var g = state.geom[win];
      put("win:" + win, { x: g.x, y: g.y, w: g.w, h: g.h });
      // 播放器没有标题栏，querySelector 返回 null、winChildRect 返回 null，
      // put 自然跳过——不是漏了，是这扇窗口本来就没有这个可寻址元素。
      put("win:" + win + ".titlebar",
          winChildRect(win, winEl(win).querySelector(".titlebar")));
    });
    if (state.open.browser && !state.minimized.browser) {
      put("addr", winChildRect("browser", els.addr));
      var tabs = els.tabStrip.querySelectorAll(".tab");
      for (var i = 0; i < tabs.length; i++) {
        put("tab:" + i, winChildRect("browser", tabs[i]));
      }
    }
    return out;
  }

  /* ── 窗口管理：split / max / min / restore ── */
  // 可用桌面 = 扣掉菜单栏与 dock。dock 是一直浮在最上层的，不扣的话
  // split 铺满高度后左半边终端的最后几行正好被 dock 压住——画面上看不出
  // 是被挡了，只觉得终端"少输出了几行"。真实 macOS 同样为 dock 留白。
  function desktopArea() {
    var mb = els.menubar ? els.menubar.offsetHeight : 26;
    var dock = els.dock ? els.dock.offsetHeight + DOCK_MARGIN * 2 : 0;
    return { x: 0, y: mb, w: CONFIG.desktop.w, h: CONFIG.desktop.h - mb - dock };
  }

  /* ── 开关程序 ──
     close 不是"另一种最小化"：最小化的窗口飞进 dock、灯还亮着、restore 能召回；
     关掉的程序原地缩一点淡出、dock 的灯灭掉、窗口从桌面上消失。两个动作在画面上
     必须一眼分得开，否则观众看到窗口没了会以为程序只是收起来了。

     载体一个都不动——tmux 会话、演员标签、已经装进图片浏览器的那张图全都还在，
     所以 open 回来的是原样，不是一个新开的空程序。这是有意的：录一段"关掉终端
     只留浏览器"的镜头，不该顺手把跑了一半的会话杀掉。 */
  var CLOSE_MS = 220;

  function closeWin(win, ms) {
    if (!state.open[win]) return;
    var el = winEl(win);
    var dur = (typeof ms === "number" ? ms : CLOSE_MS);
    state.open[win] = false;
    // 收起状态一并清掉：关掉再打开的程序不该还记着"我当时是被收进 dock 的"
    state.minimized[win] = false;
    el.style.transitionDuration = dur + "ms";
    el.style.transform = "scale(0.92)";
    el.classList.add("closing");
    el.classList.remove("minimized", "focused");
    dockEl(win).classList.remove("running", "active");
    // 动画走完才真的摘掉。期间可能又来一条 open，那时这个定时器必须认账走人，
    // 否则它会在几百毫秒后把一扇刚打开的窗口重新藏起来。
    // closing 类一直留着不摘：display:none 之后 opacity 已经不起作用，留着是
    // 第二道保险——万一哪天有人动了 .stage-window[hidden] 那条规则，窗口至少
    // 还是透明的，而不是"关掉了却整扇画在桌面上"。摘 closing 的活交给 openWin。
    setTimeout(function () {
      if (state.open[win]) return;
      el.hidden = true;
      el.style.transform = "";
    }, dur);
    sendLayout();
  }

  function openWin(win, ms) {
    if (state.open[win]) return;
    var el = winEl(win);
    var dur = (typeof ms === "number" ? ms : CLOSE_MS);
    state.open[win] = true;
    state.minimized[win] = false;
    // 先落到起始形态再补间：直接从 hidden 变可见的话没有起始值可插值，
    // 窗口是"啪"地出现，和关闭那一下的质感对不上。
    el.hidden = false;
    el.style.transitionDuration = "0ms";
    el.style.transform = "scale(0.96)";
    el.classList.add("closing");
    void el.offsetWidth;          // 强制一次重排，让上面那组值成为动画起点
    el.style.transitionDuration = dur + "ms";
    el.classList.remove("closing");
    el.style.transform = "";
    dockEl(win).classList.add("running");
    sendLayout();
  }

  function restoreWin(win, ms) {
    var el = winEl(win);
    if (state.minimized[win]) {
      state.minimized[win] = false;
      el.style.transitionDuration = (typeof ms === "number" ? ms : 380) + "ms";
      el.style.transform = "";
      el.classList.remove("minimized");
    } else if (state.prevGeom[win]) {
      state.geom[win] = state.prevGeom[win];
      delete state.prevGeom[win];
      applyGeom(win, state.geom[win], ms);
    }
    sendLayout();
  }

  function minimizeWin(win, ms) {
    if (state.minimized[win]) return;
    var el = winEl(win);
    var dockEl_ = dockEl(win);
    state.minimized[win] = true;
    // 飞向自己的 dock 图标：把图标中心换算回桌面坐标系
    var icon = dockEl_.getBoundingClientRect();
    var stage = els.stage.getBoundingClientRect();
    var scale = stage.width / CONFIG.desktop.w;
    var g = state.geom[win];
    var tx = (icon.left + icon.width / 2 - stage.left) / scale - (g.x + g.w / 2);
    var ty = (icon.top + icon.height / 2 - stage.top) / scale - (g.y + g.h / 2);
    el.style.transitionDuration = (typeof ms === "number" ? ms : 380) + "ms";
    el.style.transform = "translate(" + tx + "px," + ty + "px) scale(0.04)";
    el.classList.add("minimized");
    sendLayout();
  }

  function maximizeWin(win, ms) {
    if (state.minimized[win]) restoreWin(win, 0);
    if (!state.prevGeom[win]) {
      state.prevGeom[win] = Object.assign({}, state.geom[win]);
    }
    var a = desktopArea(), pad = 10;
    var g = { x: a.x + pad, y: a.y + pad, w: a.w - pad * 2, h: a.h - pad * 2 };
    state.geom[win] = g;
    applyGeom(win, g, ms);
    sendLayout();
  }

  // splitLayout 已删除：对开要把浏览器压到半个桌面宽，与"浏览器恒占桌面宽的
  // 75–85%"直接冲突。这两条规则无法共存，留下后者。

  // 关掉的窗口是 display:none，量不到任何尺寸。先临时露出量好再收回去——
  // 同步 reflow，不经过绘制，不会闪。三扇窗都要走这条路：任何一扇都可能在
  // 这一刻是关着的（页面重连时 broker 会先补发各程序的开关状态）。
  function withVisible(el, fn) {
    var wasHidden = el.hidden;
    el.hidden = false;
    var out = fn(el);
    el.hidden = wasHidden;
    return out;
  }

  function measureHeaders() {
    els.termHeaderH = withVisible(els.winTerm, function (w) {
      return w.querySelector(".titlebar").offsetHeight;
    });
    els.browserHeaderH = withVisible(els.winBrowser, function (w) {
      return w.querySelector(".titlebar").offsetHeight +
             w.querySelector(".browser-chrome").offsetHeight;
    });
    els.imageHeaderH = withVisible(els.winImage, function (w) {
      return w.querySelector(".titlebar").offsetHeight;
    });
    // 播放器不量：它没有标题栏，装饰高度恒为 0，见 winHeaderH。
  }

  /* ── 视频播放器 ──
     载体是页面自己的 <video>，不经过演员浏览器的帧流。播放状态搭 layout 上报
     回去（见 sendLayout）：broker 的回执要能证明"片子真的开播了"，而不是
     "开播这条指令发出去了"——这两件事在画面停在第一帧时长得一模一样。 */
  function round2(v) {
    return (typeof v === "number" && isFinite(v)) ? Math.round(v * 100) / 100 : null;
  }

  function videoState() {
    var v = els.videoView;
    if (!v) return null;
    return {
      loaded: !!(v.currentSrc || v.getAttribute("src")),
      // readyState >= 1 才有 duration/尺寸可言，报出去让 broker 分得清
      // "还没加载完"和"加载完了但没在播"。
      readyState: v.readyState,
      duration: round2(v.duration),
      currentTime: round2(v.currentTime),
      paused: !!v.paused,
      ended: !!v.ended,
      w: v.videoWidth || null,
      h: v.videoHeight || null,
      error: state.videoError
    };
  }

  function applyVideo(msg) {
    var v = els.videoView;
    if (!v) return;
    state.videoError = null;
    if (msg.url) {
      // 地址恒为 /video，服务端已带 no-store；时间戳是双保险，
      // 防中间层缓存——否则换片后 <video> 仍是上一部。
      v.src = msg.url + (msg.url.indexOf("?") >= 0 ? "&" : "?") + "_=" + Date.now();
      v.load();
    } else {
      v.removeAttribute("src");
      v.load();
    }
    sendLayout();
  }

  function applyVideoAct(msg) {
    var v = els.videoView;
    if (!v) return;
    if (msg.action === "seek") {
      // 位置先落定再谈播放：seek 之后紧跟 play 是补发快照的常规顺序
      // （机位是后连的客户端，它得先跳到当前位置再接着放）。
      if (typeof msg.sec === "number") v.currentTime = Math.max(0, msg.sec);
      sendLayout();
      return;
    }
    if (msg.action === "pause") {
      v.pause();
      sendLayout();
      return;
    }
    if (msg.action === "play") {
      var p = v.play();
      if (p && typeof p.catch === "function") {
        p.catch(function (err) {
          // 自动播放被拦下时页面一声不吭，画面停在第一帧。说出来，
          // 否则它和"正常播着但这一段本来就静止"分不开。
          state.videoError = String((err && err.name) || err);
          sendLayout();
        });
      }
    }
  }

  /* ── 全屏 HTML 展示层 ──
     整块桌面交给一份 HTML。这里只管挂 iframe 与淡入淡出，内容由 broker 的
     /slide 路由发。不做任何跨文档脚本：这块荧幕是显示器，不解释内容。 */
  function applySlide(msg) {
    var layer = els.slideLayer, frame = els.slideFrame;
    if (!layer || !frame) return;
    var dur = (typeof msg.ms === "number" ? msg.ms : 280);
    layer.style.transitionDuration = dur + "ms";
    if (msg.url) {
      frame.src = msg.url;
      layer.hidden = false;
      // 先落到起始形态再补间，与 openWin 同一条路数：直接从 hidden 变可见
      // 没有起始值可插值，画面是"啪"地出现。
      void layer.offsetWidth;
      layer.classList.add("in");
      state.slideOn = true;
    } else {
      state.slideOn = false;
      layer.classList.remove("in");
      // 等淡出走完再摘，并且认账：期间可能又来一条 open，那时这个定时器
      // 必须走人，否则它会在几百毫秒后把刚铺上的一层重新藏起来。
      setTimeout(function () {
        if (state.slideOn) return;
        layer.hidden = true;
        frame.removeAttribute("src");
      }, dur);
    }
    sendLayout();
  }

  /* ── 贴纸栏 ──
     一条挂着的说明字条，与字幕分层。样式是预定义的四种之一，
     由 broker 校验过才发下来，这里只负责摆。 */
  function applyStrap(msg) {
    var layer = els.strapLayer;
    if (!layer) return;
    layer.innerHTML = "";
    layer.className = (msg.at === "top") ? "at-top" : "at-bottom";
    var box = document.createElement("div");
    box.className = "strap strap-" + msg.style;
    if (msg.title) {
      var t = document.createElement("div");
      t.className = "strap-title";
      t.textContent = msg.title;
      box.appendChild(t);
    }
    var body = document.createElement("div");
    body.className = "strap-text";
    body.textContent = msg.text;
    box.appendChild(body);
    layer.appendChild(box);
    layer.hidden = false;
    requestAnimationFrame(function () { box.classList.add("in"); });
    clearTimeout(state.strapTimer);
    // 不给 ms 就一直挂着：贴纸栏答的是"这一段在讲什么"，讲完由指令撤，
    // 不该自己到点消失——那是字幕的行为。
    if (typeof msg.ms === "number" && msg.ms > 0) {
      state.strapTimer = setTimeout(hideStrap, msg.ms);
    }
  }

  function hideStrap() {
    var layer = els.strapLayer;
    if (!layer || layer.hidden) return;
    clearTimeout(state.strapTimer);
    var box = layer.firstChild;
    if (box) box.classList.remove("in");
    setTimeout(function () {
      layer.hidden = true;
      layer.innerHTML = "";
    }, 320);
  }

  // 量一个字符格子的实际尺寸，据此算出终端窗口能放下多少行列。
  // 现实里没有哪个终端会显示一个装不进自己窗口的网格——窗口多大网格就多大，
  // 所以这个值要上报给 broker 去改 tmux 尺寸，而不是两边各定各的。
  function termCellH() {
    var cs = getComputedStyle(els.termScreen);
    return parseFloat(cs.lineHeight) || (parseFloat(cs.fontSize) * 1.35);
  }

  function termGrid() {
    var probe = document.createElement("span");
    var cs = getComputedStyle(els.termScreen);
    probe.style.cssText = "position:absolute;visibility:hidden;white-space:pre;" +
      "font-family:" + cs.fontFamily + ";font-size:" + cs.fontSize;
    probe.textContent = "0".repeat(100);
    document.body.appendChild(probe);
    var cw = probe.getBoundingClientRect().width / 100;
    document.body.removeChild(probe);
    var lh = parseFloat(cs.lineHeight) || (parseFloat(cs.fontSize) * 1.35);

    var body = els.winTerm.querySelector(".term-body");
    var pad = getComputedStyle(body);
    var w = body.clientWidth - parseFloat(pad.paddingLeft) - parseFloat(pad.paddingRight);
    var h = body.clientHeight - parseFloat(pad.paddingTop) - parseFloat(pad.paddingBottom);
    var rows = Math.max(6, Math.floor(h / lh));
    // 视口高度钉成整行数 × 行高。剩下那不到一行的空隙留给 .term-body，
    // 不留给视口：视口里挂半行字的话，broker 换算行号时那半行既算看得见
    // 又算看不见，取景就会差一行——而差一行在回执里完全看不出来。
    if (els.termScroll.style.height !== (rows * lh) + "px") {
      els.termScroll.style.height = (rows * lh) + "px";
      // 视口高度一变，能滚的范围就变了，位置得重摆一次。
      // 尤其是刚加载那一刻：高度是在这儿第一次被设上的，在此之前容器跟内容
      // 一样高、根本滚不动，补发过来的位置会被静静夹成 0——画面停在最上面，
      // 而 broker 记着的是另一行。
      applyTermScroll();
    }
    // 字符格子的尺寸与网格原点一并上报：broker 靠这三个值把 term:r12c40
    // 换算成桌面坐标，不必自己猜字体度量。
    var br = winChildRect("term", body);
    return {
      cols: Math.max(20, Math.floor(w / cw)),
      rows: rows,
      cellW: cw,
      cellH: lh,
      x: br ? br.x + parseFloat(pad.paddingLeft) : null,
      y: br ? br.y + parseFloat(pad.paddingTop) : null,
      // 视口现在停在缓冲区的哪一段。缓冲区可以有几千行而窗口只有几十行，
      // broker 的 term:rows / term:match 是按**画面上第几行**算的，
      // 没有这三个数它就只能假设"看的永远是最后一屏"——人一回看历史，
      // 镜头就对着别处，而回执里每个字段都正常。
      scrollTop: els.termScroll.scrollTop,
      bufferLines: state.term.lines.length,
      base: state.term.base,
      stuck: state.term.stuck
    };
  }

  /* ── 终端缓冲区：存、画、滚 ── */

  function termScrollMax() {
    var sc = els.termScroll;
    return Math.max(0, sc.scrollHeight - sc.clientHeight);
  }

  // 把视口摆到 broker 说的那一行。贴底时直接顶到底：按行号算出来的像素值
  // 可能比真实底部差半像素，那半像素会让下一行输出进来时画面差一点点没到底。
  //
  // 缓冲区一变就要重摆一次（见 applyTerm）：滚动指令可能在这块荧幕还没拿到
  // 内容时就到了——它记下位置，等内容到了再落位，而不是停在 0 或贴回底部。
  function applyTermScroll() {
    var T = state.term, sc = els.termScroll;
    sc.scrollTop = T.stuck
      ? termScrollMax()
      : Math.min(T.top * termCellH(), termScrollMax());
  }

  function termLineEl(text) {
    var d = document.createElement("div");
    d.className = "term-line";
    d.innerHTML = ansiToHtml(text);
    return d;
  }

  // broker 推的是增量：base（它丢掉了多少行）+ from（从哪一行起变了）+ 变化后
  // 的那一段。整段重推的成本不在带宽，在画面——几千行整块重画，人正回看的
  // 那几行会在脚下抖一下。
  function applyTerm(msg) {
    var T = state.term, host = els.termScreen;
    var base = msg.base | 0, from = msg.from | 0;
    if (base < T.base || from < T.base) {
      // 缓冲区被整段换掉了（会话重开、clear-history、改过窗口尺寸后重取）。
      // 旧的一行都不留——留着就会和新的接不上，而接不上的地方看起来像
      // 一段正常输出。
      host.innerHTML = "";
      T.lines = [];
      T.base = base;
    } else if (base > T.base) {
      // broker 丢了最老的一段，这边同步丢。
      var cut = base - T.base;
      for (var i = 0; i < cut && host.firstChild; i++) {
        host.removeChild(host.firstChild);
      }
      T.lines.splice(0, cut);
      T.base = base;
      // 行号基准跟着前移，与 broker 那边同一个算式。少挪这一下，人正在回看的
      // 那几行会自己往上走一段。
      T.top = Math.max(0, T.top - cut);
    }
    var at = Math.max(0, from - T.base);
    T.lines.length = at;
    while (host.children.length > at) host.removeChild(host.lastChild);
    for (var j = 0; j < msg.lines.length; j++) {
      T.lines.push(msg.lines[j]);
      host.appendChild(termLineEl(msg.lines[j]));
    }
    // 贴底就跟着走，这是真实终端的行为；人往回滚过就钉在原处——那正是回看，
    // 被新输出拽回底部的话这块缓冲区就白有了。
    applyTermScroll();
  }

  // 滚动是画面上看得见的动作，所以走补间。不用 scroll-behavior:smooth：
  // 那个时长是浏览器定的，而这块画面要被录进片子，节奏得由指令说了算。
  // 位置立刻落定，动画只管好看。
  //
  // 这两件事必须分开，而且分开的方式很关键：滚动**位置**一步到位地写进
  // scrollTop，视觉上的移动交给一条 CSS transition（先把内容反向平移回原处，
  // 再让它归零，看起来就是滚过去的）。
  //
  // 曾经是一个 rAF 补间逐帧改 scrollTop，看起来一样、错法很脏：浏览器判定
  // 标签不可见时会冻住 rAF，也会把定时器压到秒级，于是补间一帧都不跑——
  // 滚动静默地什么都没发生，而指令返回成功、行号照报。2026-08-20 实测撞到：
  // 同一条 `term scroll --to-end`，前台标签滚了，后台标签一动不动。
  // 画面对不对不能取决于哪个标签正被人看着。
  function termScrollTo(top, stuck, ms) {
    var T = state.term, sc = els.termScroll, host = els.termScreen;
    var from = sc.scrollTop;
    var dur = typeof ms === "number" ? ms : 400;
    // 位置和贴底与否都听 broker 的，这块荧幕不自己解释。
    //
    // 自己解释过一版，错法很难看：夹进"我这块荧幕的缓冲区有多少行"里。刚连上
    // 的荧幕（录制机位每次 rec start 都是新开的一页）此刻一行都还没有，目标被
    // 夹成 0、还顺手把自己判成贴底，等快照到了就一路贴回底部——画面停在最后
    // 一屏，而指令回执写着它在第 6 行。几块荧幕各画各的，谁也不算错。
    T.top = Math.max(0, top | 0);
    T.stuck = !!stuck;
    applyTermScroll();
    var delta = from - sc.scrollTop;
    if (delta && dur > 0) {
      host.style.transitionDuration = "0ms";
      host.style.transform = "translateY(" + delta + "px)";
      void host.offsetWidth;          // 强制一次重排，让上面那个值成为动画起点
      host.style.transitionDuration = dur + "ms";
      host.style.transform = "";
    }
    // 位置已经是最终值了，layout 立刻就能报——broker 的行号基准跟着变，
    // 不必等动画。
    sendLayout();
  }

  // 改终端字号。它连带改的是字符格子的宽高，而列数行数是"窗口内容区 ÷ 格子"
  // 算出来的，所以这一下会一路改到 tmux 的尺寸上。改完必须立刻重报一次 layout：
  // broker 的行号基准（term:rows / term:match 靠它换算成桌面坐标）是按旧格子
  // 算的，不重报的话取景会对着别处，而回执里每个字段都正常。
  function applyTermFontSize(px) {
    var v = Math.max(8, Math.min(64, Number(px) || 13));
    document.documentElement.style.setProperty("--term-fs", v + "px");
    // 视口高度钉成"整行数 × 行高"，行高变了要重算——termGrid() 自己会做，
    // 这里只负责把重算之后的网格报回去。补发期间报不出去也没关系：
    // synced 到了会再报一次，那一次报的才是最终的。
    sendLayout();
  }

  // layout 上报的几何只服务于两件事：终端的字符网格，以及桌面级 ref 的矩形。
  // 它不再决定演员视口，也不再决定浏览器窗口该多大——那两样的作者是 broker。
  // metrics 是这块荧幕的长相（可用区、浏览器窗口的装饰高度），只有这里量得到，
  // broker 算几何要用。
  function sendLayout() {
    // 补发还没走完就不报。刚加载的这一刻手上是出厂几何（终端 900x560），
    // 报上去 broker 会当真——照它 resize tmux 会话，等补发的真几何到了再
    // resize 回来。一来一回两次 SIGWINCH，zsh 每次重印提示符，旧的那行留在
    // 历史里，于是每开一次机位（rec start 都是新开一页）画面上就多堆一行。
    // 报得晚几十毫秒没有任何代价，报得早的代价是往会话里写垃圾。
    if (state.syncing) return;
    var windows = {};
    WINS.forEach(function (w) { windows[w] = contentRect(w); });
    send({
      t: "layout",
      uiVersion: CONFIG.uiVersion,
      contentId: CONFIG.contentId,
      instanceId: CONFIG.instanceId,
      desktop: { w: CONFIG.desktop.w, h: CONFIG.desktop.h },
      windows: windows,
      // 播放状态与全屏层现状搭这趟车。它们与几何同源——都是"只有这块荧幕
      // 量得到"的事实，而 broker 的回执要拿它们证明世界真的变了：
      // "片子开播了"和"开播这条指令发出去了"，在画面停在第一帧时长得一样。
      video: videoState(),
      slide: { on: !!state.slideOn },
      metrics: {
        area: desktopArea(),
        menubar: els.menubar ? els.menubar.offsetHeight : 26,
        browserHeader: els.browserHeaderH
      },
      termGrid: termGrid(),
      elements: collectElements()
    });
  }

  function send(obj) {
    if (state.ws && state.ws.readyState === WebSocket.OPEN) {
      state.ws.send(JSON.stringify(obj));
    }
  }

  /* 帧按自身比例塞进窗口内容区，取较小的那个缩放比——宁可留空边也不拉伸。
     窗口正在补间时量到的是动画途中的尺寸，所以每帧都重算一次，
     画面跟着窗口一起长，而不是等补间结束才对齐。 */
  function fitCanvas(fw, fh) {
    if (fw) { state.frameW = fw; state.frameH = fh; }
    fw = state.frameW; fh = state.frameH;
    var body = els.winBrowser.querySelector(".browser-body");
    var bw = body.clientWidth, bh = body.clientHeight;
    if (!fw || !fh || !bw || !bh) return;
    var k = Math.min(bw / fw, bh / fh);
    els.canvas.style.width = Math.round(fw * k) + "px";
    els.canvas.style.height = Math.round(fh * k) + "px";
  }

  // 补间期间页面往往是静止的，一帧都不发——只在收帧时重排的话，画面会僵在
  // 旧尺寸直到补间结束才跳一下。这里每帧跟一次，让画面和窗口一起长。
  function trackFit(ms) {
    var until = performance.now() + (typeof ms === "number" ? ms : 300) + 120;
    (function step() {
      fitCanvas();
      if (performance.now() < until) requestAnimationFrame(step);
    })();
  }

  /* ── 帧管线：离屏解码 + 只画最新帧 + FPS 节流 ── */
  function pushFrame(b64) {
    state.pendingFrame = b64; // 覆盖旧的待绘帧，积压帧直接丢弃
    if (!state.drawing) drainFrame();
  }

  function drainFrame() {
    var b64 = state.pendingFrame;
    if (b64 === null || state.drawing) return;
    var minInterval = 1000 / Math.max(1, state.fpsLimit || 30);
    var now = (typeof performance !== "undefined" && performance.now) ? performance.now() : Date.now();
    var elapsed = now - (state.lastFrameDrawAt || 0);
    if (state.lastFrameDrawAt > 0 && elapsed < minInterval) {
      if (!state.frameThrottleTimer) {
        state.frameThrottleTimer = setTimeout(function () {
          state.frameThrottleTimer = null;
          drainFrame();
        }, Math.max(1, Math.ceil(minInterval - elapsed)));
      }
      return;
    }
    state.pendingFrame = null;
    state.drawing = true;
    var img = new Image();
    img.onload = function () {
      requestAnimationFrame(function () {
        var c = els.canvas;
        if (c.width !== img.naturalWidth || c.height !== img.naturalHeight) {
          c.width = img.naturalWidth;
          c.height = img.naturalHeight;
        }
        els.ctx.imageSmoothingEnabled = true;
        els.ctx.imageSmoothingQuality = "high";
        els.ctx.drawImage(img, 0, 0);
        fitCanvas(img.naturalWidth, img.naturalHeight);
        state.lastFrameDrawAt = (typeof performance !== "undefined" && performance.now) ? performance.now() : Date.now();
        if (!state.firstFrameSent) {
          state.firstFrameSent = true;
          send({ t: "ready" });
        }
        state.drawing = false;
        drainFrame(); // 期间若有新帧，接着画最新那帧
      });
    };
    img.onerror = function () { state.drawing = false; drainFrame(); };
    img.src = "data:image/jpeg;base64," + b64;
  }

  /* ── 虚拟鼠标 ── */
  function moveCursor(x, y, ms, ease) {
    els.vcursor.style.transitionDuration = (typeof ms === "number" ? ms : 200) + "ms";
    els.vcursor.style.transitionTimingFunction = ease || "cubic-bezier(.4,0,.2,1)";
    // 箭头尖端不在元素左上角：描边宽 1.2 居中，路径整体内缩了 0.6，
    // 乘缩放比 1.58 得 0.9px。改 index.html 里的 svg 尺寸必须同步改这里，
    // 否则鼠标看着总是点偏一点点，而且偏得很难被发现。
    els.vcursor.style.transform =
      "translate(" + (x - 0.9) + "px," + (y - 0.9) + "px)";
    state.cursorX = x;
    state.cursorY = y;
  }

  function clickEffect(phase) {
    if (phase === "down") {
      els.vcursor.classList.add("pressed");
      var r = document.createElement("div");
      r.className = "ripple";
      r.style.left = (state.cursorX || 0) + "px";
      r.style.top = (state.cursorY || 0) + "px";
      els.rippleLayer.appendChild(r);
      setTimeout(function () { r.remove(); }, 400);
    } else {
      els.vcursor.classList.remove("pressed");
    }
  }

  /* ── 字幕 ──
     多行堆叠：新的从底下进来，旧的往上顶，最多 3 行，每行按自己的时长各自退场。
     以前是一句顶掉一句，讲到第二句时第一句已经没了——观众想回看上一句时
     画面上什么都没有。每行独立计时而不是整块一起清，是因为它们本来就是
     不同时刻说出来的话，共用一个到期时间会让先说的那句活得比该有的久。 */
  var CAPTION_MAX_LINES = 3;
  var CAPTION_MAX_MS = 8000;

  function showCaption(text, ms, speech) {
    if (state.narrationMode === "silent" && ROLE !== "camera") return;
    var line = document.createElement("div");
    line.className = "caption-line";
    line.textContent = text;
    els.caption.appendChild(line);
    // 超出上限先挤掉最老的那行，再让新行淡入——顺序反过来会看到 4 行同框。
    // 只数还活着的：正在淡出的那些仍挂在 DOM 上（要走完动画才摘），
    // 把它们算进来会连累下一行被提前顶掉。
    var live = liveCaptions();
    while (live.length > CAPTION_MAX_LINES) {
      dropCaption(live.shift());
    }
    requestAnimationFrame(function () { line.classList.add("in"); });

    var life = typeof ms === "number" ? ms : 3000;
    // 8 秒封顶只管纯字幕：开口的那句，字幕留多久由声音多长决定，一句 12 秒的话
    // 字幕在第 8 秒就走会让后半句没字可看。
    if (!speech) life = Math.min(life, CAPTION_MAX_MS);
    line._timer = setTimeout(function () { dropCaption(line); }, life);
    if (typeof els.onDirectorCaption === "function") els.onDirectorCaption(text);
  }

  function liveCaptions() {
    return Array.prototype.filter.call(
      els.caption.children,
      function (n) { return n.classList && n.classList.contains("caption-line") && !n._gone; }
    );
  }

  function dropCaption(line) {
    if (!line || line._gone) return;
    line._gone = true;
    clearTimeout(line._timer);
    line.classList.remove("in");
    // 等淡出走完再摘，否则元素瞬间消失，上面几行会往下跳一格
    setTimeout(function () {
      if (line.parentNode) line.parentNode.removeChild(line);
    }, 350);
  }

  /* ── 语音 ──
     broker 发来一句的音频地址，这里放、并把进展报回去：开始放了 / 放完了 /
     被浏览器拦了。broker 靠这几条判断"这句讲完没有、有没有人听见"，所以
     **放没放出来必须如实报**——play() 被拦下时页面一声不吭，不报的话 broker
     会把"发出去了"当成"说出来了"。

     浏览器不放没有用户手势的有声播放。被拦下时露出「启用声音」按钮，人点一下
     之后这张页面上的播放就都放行了（浏览器记的是这张页面被人碰过）。 */
  var speechState = { audio: null, id: null, startedAt: 0, ms: 0, browserSpeaking: false, lastEndedAt: 0 };
  var desktopExecuting = false;
  var desktopExecutingTimer = null;

  function markDesktopExecuting(durationMs) {
    var ms = typeof durationMs === "number" && durationMs > 0 ? durationMs : 8000;
    if (desktopExecutingTimer) {
      clearTimeout(desktopExecutingTimer);
      desktopExecutingTimer = null;
    }
    if (!desktopExecuting) {
      desktopExecuting = true;
      notifyParentState({ voiceExecuting: true });
    }
    desktopExecutingTimer = setTimeout(function () {
      desktopExecutingTimer = null;
      if (desktopExecuting) {
        desktopExecuting = false;
        notifyParentState({ voiceExecuting: false });
      }
    }, ms);
  }

  function clearDesktopExecuting() {
    if (desktopExecutingTimer) {
      clearTimeout(desktopExecutingTimer);
      desktopExecutingTimer = null;
    }
    if (desktopExecuting) {
      desktopExecuting = false;
      notifyParentState({ voiceExecuting: false });
    }
  }

  function isAiSpeakingNow() {
    return !!(speechState.id || speechState.browserSpeaking);
  }

  function playBrowserFallbackTts(text, lang) {
    if (ROLE === "camera" || state.narratorMuted) return false;
    var clean = String(text || "").trim();
    if (!clean || typeof window.speechSynthesis === "undefined" || typeof SpeechSynthesisUtterance === "undefined") {
      return false;
    }
    try {
      window.speechSynthesis.cancel();
      var utter = new SpeechSynthesisUtterance(clean);
      utter.lang = (lang === "en") ? "en-US" : "zh-CN";
      utter.rate = 1.05;
      utter.onstart = function () {
        speechState.browserSpeaking = true;
        notifyParentState({ voiceSpeaking: true });
      };
      utter.onend = function () {
        speechState.browserSpeaking = false;
        speechState.lastEndedAt = Date.now();
        notifyParentState({ voiceSpeaking: isAiSpeakingNow() });
      };
      utter.onerror = function () {
        speechState.browserSpeaking = false;
        speechState.lastEndedAt = Date.now();
        notifyParentState({ voiceSpeaking: isAiSpeakingNow() });
      };
      speechState.browserSpeaking = true;
      notifyParentState({ voiceSpeaking: true });
      window.speechSynthesis.speak(utter);
      return true;
    } catch (e) {
      speechState.browserSpeaking = false;
      return false;
    }
  }

  function speechAudio() {
    if (speechState.audio) return speechState.audio;
    var a = new Audio();
    a.preload = "auto";
    a.addEventListener("ended", function () {
      if (speechState.id) send({ t: "speech", id: speechState.id, event: "ended" });
      speechState.id = null;
      speechState.lastEndedAt = Date.now();
      notifyParentState({ voiceSpeaking: isAiSpeakingNow() });
    });
    a.addEventListener("error", function () {
      if (!speechState.id) return;
      send({ t: "speech", id: speechState.id, event: "error",
             error: "media error " + (a.error ? a.error.code : "?") });
      speechState.id = null;
      speechState.lastEndedAt = Date.now();
      notifyParentState({ voiceSpeaking: isAiSpeakingNow() });
    });
    speechState.audio = a;
    return a;
  }

  function startSpeechAudio(id, late) {
    var a = speechState.audio;
    if (!a || state.narratorMuted) return;
    a.muted = false;
    var p = a.play();
    function started() {
      if (!state.soundUnlocked) {
        state.soundUnlocked = true;
        if (els.soundUnlock) els.soundUnlock.hidden = true;
        if (els.stage) els.stage.dataset.soundUnlocked = "true";
        notifyParentState({ soundUnlocked: true });
      }
      if (speechState.id === id) send({ t: "speech", id: id, event: "started", late: !!late });
    }
    if (!p || typeof p.then !== "function") { started(); return; }
    p.then(started, function (err) {
      var name = String((err && err.name) || err);
      // 换句打断上一句时，上一句的 play() 会以 AbortError 收场——那不是被拦。
      if (name === "AbortError") return;
      send({ t: "speech", id: id, event: "blocked", error: name });
      if (name === "NotAllowedError") showSoundUnlock();
    });
  }

  function playSpeech(msg) {
    if (ROLE === "camera") return;
    var a = speechAudio();
    speechState.id = String(msg.id);
    speechState.ms = msg.ms || 0;
    speechState.startedAt = Date.now();
    a.muted = !!state.narratorMuted;
    a.src = msg.url;
    if (state.narratorMuted) {
      try { a.pause(); } catch (e) {}
      return;
    }
    notifyParentState({ voiceSpeaking: true });
    startSpeechAudio(speechState.id, false);
  }

  function setNarratorEnabled(on, opts) {
    var nextMuted = !on;
    var changed = state.narratorMuted !== nextMuted;
    state.narratorMuted = nextMuted;
    if (els.stage) els.stage.dataset.narrator = nextMuted ? "muted" : "on";
    var a = speechState.audio;
    if (a) {
      a.muted = nextMuted;
      if (nextMuted) {
        try { a.pause(); } catch (e) {}
      } else if (speechState.id) {
        var elapsed = Date.now() - speechState.startedAt;
        if (speechState.ms - elapsed > 400) {
          try { a.currentTime = elapsed / 1000; } catch (e) {}
          startSpeechAudio(speechState.id, true);
        }
      }
    }
    if (changed && !(opts && opts.silentParent)) {
      notifyParentState({ narrator: !state.narratorMuted });
    }
  }

  var NARRATION_STAGE_TEXT = {
    broadcast: "声音 + 字幕",
    mute_audio: "只看字幕",
    silent: "安静模式 · 声音和字幕已关闭"
  };

  function normalizeNarrationMode(raw) {
    if (raw === "broadcast" || raw === "mute_audio" || raw === "silent") return raw;
    return "broadcast";
  }

  function setNarrationMode(nextMode, opts) {
    var mode = normalizeNarrationMode(nextMode);
    var changed = state.narrationMode !== mode;
    state.narrationMode = mode;
    setNarratorEnabled(mode === "broadcast", { silentParent: true });
    if (els.stage) els.stage.dataset.narration = mode;
    if (els.narrationBadge) {
      els.narrationBadge.hidden = (ROLE === "camera");
      els.narrationBadge.dataset.mode = mode;
    }
    if (els.narrationBadgeText) {
      els.narrationBadgeText.textContent = NARRATION_STAGE_TEXT[mode] || NARRATION_STAGE_TEXT.broadcast;
    }
    if (els.caption) els.caption.dataset.mode = mode;
    if (ROLE !== "camera") {
      if (els.captionSilentBar) els.captionSilentBar.hidden = (mode !== "silent");
      if (els.captionModeMeta) {
        els.captionModeMeta.hidden = (mode !== "mute_audio");
        if (mode === "mute_audio") {
          if (els.captionTag) els.captionTag.textContent = "实时字幕";
          if (els.captionHint) els.captionHint.textContent = "已静音";
        }
      }
      if (mode === "silent") {
        liveCaptions().forEach(dropCaption);
      }
    }
    if (changed && !(opts && opts.silentParent)) {
      notifyParentState({ narrationMode: mode, narrator: !state.narratorMuted });
    }
  }

  function stopSpeech(id) {
    if (!id && speechState.browserSpeaking && typeof window.speechSynthesis !== "undefined") {
      try { window.speechSynthesis.cancel(); } catch (e) {}
      speechState.browserSpeaking = false;
      speechState.lastEndedAt = Date.now();
    }
    var a = speechState.audio;
    if (!a || (id && speechState.id !== String(id))) {
      notifyParentState({ voiceSpeaking: isAiSpeakingNow() });
      return;
    }
    speechState.id = null;
    speechState.lastEndedAt = Date.now();
    a.pause();
    a.removeAttribute("src");
    a.load();
    notifyParentState({ voiceSpeaking: isAiSpeakingNow() });
  }

  function showSoundUnlock() {
    if (ROLE === "camera" || !els.soundUnlock) return;
    els.soundUnlock.hidden = false;
  }

  function unlockAudio() {
    if (ROLE === "camera") return;
    state.soundUnlocked = true;
    if (els.soundUnlock) els.soundUnlock.hidden = true;
    if (els.stage) els.stage.dataset.soundUnlocked = "true";
    try {
      var Ctx = window.AudioContext || window.webkitAudioContext;
      if (Ctx) {
        if (!els.unlockAudioCtx) els.unlockAudioCtx = new Ctx();
        if (els.unlockAudioCtx.state === "suspended" && els.unlockAudioCtx.resume) {
          els.unlockAudioCtx.resume().catch(function () {});
        }
      }
    } catch (e) {}
    // 正在说的那句还剩不少且未静音，就从当前位置接着放；剩得不多就算了，下一句自然能放。
    var id = speechState.id, a = speechState.audio;
    var elapsed = Date.now() - speechState.startedAt;
    if (!state.narratorMuted && id && a && speechState.ms - elapsed > 400) {
      try { a.currentTime = elapsed / 1000; } catch (e) { /* 还没加载好就从头放 */ }
      startSpeechAudio(id, true);
    }
    notifyParentState({ soundUnlocked: true });
  }

  function setupSoundUnlock() {
    if (ROLE === "camera") return null;
    var btn = document.createElement("button");
    btn.type = "button";
    btn.id = "sound-unlock";
    btn.hidden = true;
    btn.textContent = "🔈 启用声音";
    btn.title = "浏览器拦下了语音播放，点一下之后这张页面就能放出声";
    btn.addEventListener("click", function () {
      unlockAudio();
    });
    document.body.appendChild(btn);
    return btn;
  }

  /* ── 浮层标注 ──
     和字幕平行的一套东西，刻意不复用 showCaption：字幕是一列往上堆的文字流，
     浮层是各自定位、各自计时、可被 id 点名撤下的独立元素。共用一套生命周期
     只会让"撤下这张图"顺手把还该在的字幕一起清掉。
     坐标直接用桌面 px——#stage 本身就按 desktop.w/h 布局再整体 scale，
     跟 applyGeom 同一套路，这里不需要额外换算。 */
  var overlays = [];

  function showOverlay(msg) {
    // 同 id 重发视为替换：讲解时改一版图示是常事，两张叠着才是意外
    if (msg.id) clearOverlay(msg.id);

    var box = document.createElement("div");
    box.className = "overlay-item overlay-" + msg.kind +
                    " overlay-enter-" + (msg.enter || "fade");
    box._oid = msg.id || null;

    var at = msg.at;
    if (at) {
      box.style.left = at.x + "px";
      box.style.top = at.y + "px";
      if (at.w) box.style.width = at.w + "px";
      if (at.h) box.style.height = at.h + "px";
    } else {
      box.classList.add("overlay-centered");
    }

    // 内容装在 body 里而不是 box 上：box 只管定位和进场变换，body 只管长相。
    // 合成一层的话，居中态需要 transform 定位，就和进场动画抢同一个属性。
    if (msg.kind === "highlight") {
      // 纯圈选，不放内容——遮罩靠 CSS 的超大 box-shadow 打出去
      box.classList.add("overlay-hole");
    } else {
      var body = document.createElement("div");
      body.className = "overlay-body";
      if (msg.kind === "image") {
        var img = document.createElement("img");
        img.src = msg.content;
        body.appendChild(img);
      } else {
        // card / title 收的是 HTML 片段，按片段渲染是这条协议的用途本身
        body.innerHTML = msg.content;
      }
      box.appendChild(body);
    }

    els.overlayLayer.appendChild(box);
    overlays.push(box);
    requestAnimationFrame(function () { box.classList.add("in"); });

    var life = typeof msg.ms === "number" ? msg.ms : 3000;
    box._timer = setTimeout(function () { dropOverlay(box); }, life);
  }

  function dropOverlay(box) {
    if (!box || box._gone) return;
    box._gone = true;
    clearTimeout(box._timer);
    box.classList.remove("in");
    var i = overlays.indexOf(box);
    if (i >= 0) overlays.splice(i, 1);
    // 等淡出动画走完再摘，否则浮层是"啪"地消失而不是退场
    setTimeout(function () {
      if (box.parentNode) box.parentNode.removeChild(box);
    }, 320);
  }

  function clearOverlay(id) {
    // 不带 id = 全撤；带 id 只撤那一个，别的继续按自己的 ms 走完
    overlays.slice().forEach(function (box) {
      if (!id || box._oid === id) dropOverlay(box);
    });
  }

  /* ── 假浏览器工具栏 ── */
  function applyChrome(msg) {
    if (msg.url !== undefined) els.addrUrl.textContent = msg.url;
    if (msg.title !== undefined) {
      els.tabTitle.textContent = msg.title || "New Tab";
      els.browserTitle.textContent = msg.title || "Chrome";
    }
    if (msg.loading !== undefined) {
      els.spinner.classList.toggle("on", !!msg.loading);
    }
    if (msg.tabs) renderTabs(msg.tabs);
  }

  /* ── 演员标签在不在 ──
     不在就露出空白起始页，把画面遮掉。留着最后那一帧是最坏的选择：它和
     "页面正好没动"长得一模一样，人会对着一张几小时前的截图以为是实时画面。
     地址栏和标签标题一并复位，整扇窗口就是浏览器刚打开的样子。 */
  function applyActorState(alive) {
    if (!els.newtab) return;
    els.newtab.hidden = !!alive;
    if (!alive) {
      els.canvas.width = els.canvas.width;   // 清空画布，别留半张旧图在下面
      els.addrUrl.textContent = "";
      els.spinner.classList.remove("on");
      if (els.tabTitle) els.tabTitle.textContent = "New Tab";
      els.browserTitle.textContent = "Chrome";
    }
  }

  // 标签条镜像舞台 Chrome 的真实 tab 列表；active 标签跟随机位。
  function renderTabs(tabs) {
    els.tabStrip.innerHTML = "";
    tabs.forEach(function (t) {
      var tab = document.createElement("div");
      tab.className = "tab" + (t.active ? " active" : "");
      var fav = document.createElement("span");
      fav.className = "tab-favicon";
      var title = document.createElement("span");
      title.className = "tab-title";
      title.textContent = t.title || "New Tab";
      tab.appendChild(fav);
      tab.appendChild(title);
      els.tabStrip.appendChild(tab);
      if (t.active) els.tabTitle = title;
    });
    // 标签数变了，tab:<n> 的矩形也就变了——快照必须跟着重报，
    // 否则 broker 手上的 ref 表停留在上一批标签上。
    sendLayout();
  }

  /* ── 消息分发 ── */
  function onMessage(ev) {
    var msg;
    try { msg = JSON.parse(ev.data); } catch (e) { return; }
    switch (msg.t) {
      case "hello":
        if (msg.desktop && !state.customResolution) { CONFIG.desktop = msg.desktop; fitStage(); }
        if (msg.browser) {
          state.viewport = msg.browser;   // 仅供参考，几何不再受它约束
          measureHeaders();
        }
        // 这里不报：补发还没走完，手上还是出厂几何。broker 把整份现状发完
        // 会补一条 synced，那时才报，报的才是真的。
        break;
      case "viewport":
        if (msg.w && msg.h) {
          state.viewport = { w: msg.w, h: msg.h };
        }
        break;
      case "reload":
        // broker 说这块荧幕的资产版本与它不符。每个目标版本最多只自动刷新一次
        // （记在 sessionStorage），避免 broker 未重启或缓存未更新时陷入无限刷新死循环。
        var reloadKey = "frago_desktop_reloaded_" + String(msg.want || CONFIG.uiVersion || "");
        try {
          if (sessionStorage.getItem(reloadKey) === String(CONFIG.uiVersion)) break;
          sessionStorage.setItem(reloadKey, String(CONFIG.uiVersion));
        } catch (e) { /* 隐私模式禁 sessionStorage 时忽略 */ }
        location.reload();
        break;
      case "synced":
        // 世界状态补发完毕：开关、几何、焦点、终端缓冲区都已就位。
        state.syncing = false;
        sendLayout();
        break;
      case "frame":
        // 有帧就说明演员标签活着。broker 的状态消息是权威，这里只是兜底：
        // 万一那条消息丢了，画面一动起来就该把起始页收掉。
        if (els.newtab && !els.newtab.hidden) applyActorState(true);
        pushFrame(msg.data);
        break;
      case "actor":
        applyActorState(msg.alive);
        break;
      case "term":
        applyTerm(msg);
        break;
      case "term.scroll":
        termScrollTo(msg.top, msg.stuck, msg.ms);
        break;
      case "term.fontsize":
        applyTermFontSize(msg.px);
        break;
      case "cursor":
        markDesktopExecuting(6500);
        moveCursor(msg.x, msg.y, msg.ms, msg.ease);
        break;
      case "click":
        markDesktopExecuting(6500);
        clickEffect(msg.phase);
        break;
      case "focus":
        applyFocus(msg.win, msg.order);
        break;
      case "win":
        if (!state.geom[msg.win]) break;
        if (msg.action === "close") { closeWin(msg.win, msg.ms); break; }
        if (msg.action === "open") { openWin(msg.win, msg.ms); break; }
        if (msg.action === "min") { minimizeWin(msg.win, msg.ms); break; }
        if (msg.action === "max") { maximizeWin(msg.win, msg.ms); break; }
        if (msg.action === "restore") { restoreWin(msg.win, msg.ms); break; }
        state.geom[msg.win] = { x: msg.x, y: msg.y, w: msg.w, h: msg.h };
        applyGeom(msg.win, state.geom[msg.win], msg.ms);
        sendLayout(); // 元素矩形跟着窗口变了，重报一次快照
        break;
      case "image":
        // 这条只管**内容**：图片浏览器窗口开没开由 win 消息（action: open/close）
        // 决定，和另外两扇窗走同一条路。两者曾经合在一起——"有图=窗口在"——
        // 于是图片浏览器成了唯一一个用别的机制开关的程序，而 window close
        // 对它无效且不报错。
        els.imageTitle.textContent = msg.name || "Preview";
        if (msg.url) {
          // 地址恒为 /image，服务端已带 no-store；这里再加时间戳是双保险，
          // 防任何中间层缓存——否则换图后 <img> 仍是第一张。
          els.imageView.src = msg.url + "?_=" + Date.now();
        } else {
          els.imageView.removeAttribute("src");
        }
        sendLayout();
        break;
      case "video":
        // 与 image 同构：这条只管**内容**，播放器窗口开没开由 win 消息决定。
        applyVideo(msg);
        break;
      case "video.act":
        applyVideoAct(msg);
        break;
      case "slide":
        applySlide(msg);
        break;
      case "strap":
        applyStrap(msg);
        break;
      case "strap.hide":
        hideStrap();
        break;
      case "chrome":
        applyChrome(msg);
        break;
      case "say":
        showCaption(msg.text, msg.ms, !!msg.speech);
        if (msg.browser_tts && !msg.speech) {
          playBrowserFallbackTts(msg.text, msg.lang);
        }
        break;
      case "batch.aborted":
        clearDesktopExecuting();
        showToast("已停止当前操作", { ms: 2000 });
        notifyParentState({ voiceNotice: "已停止" });
        break;
      case "speech.play":
        playSpeech(msg);
        break;
      case "speech.stop":
        stopSpeech(msg.id);
        break;
      case "overlay":
        markDesktopExecuting(8000);
        showOverlay(msg);
        break;
      case "overlay.clear":
        clearOverlay(msg.id);
        break;
      case "browser.mode":
        applyBrowserMode(msg);
        break;
      case "stage.reset":
        clearDesktopExecuting();
        if (els.onStageReset) els.onStageReset(msg);
        break;
    }
  }

  /* ── 连接管理：断了按可见性退避重连，切回桌面或连上时立即唤醒 ── */
  function scheduleReconnect() {
    if (state.reconnectTimer) clearTimeout(state.reconnectTimer);
    state.reconnectAttempts = (state.reconnectAttempts || 0) + 1;
    // 前 3 次保持 1s 快连；之后若桌面可见退避至 3s，若藏在后台槽位退避至 5s
    var delay = state.reconnectAttempts <= 3
      ? 1000
      : (isStageVisible() ? 3000 : 5000);
    state.reconnectTimer = setTimeout(function () {
      state.reconnectTimer = null;
      connect();
    }, delay);
  }

  function connect() {
    if (state.reconnectTimer) {
      clearTimeout(state.reconnectTimer);
      state.reconnectTimer = null;
    }
    if (state.ws && (state.ws.readyState === WebSocket.OPEN ||
        state.ws.readyState === WebSocket.CONNECTING)) {
      return;
    }
    var ws;
    try {
      ws = new WebSocket(CONFIG.brokerWs);
    } catch (e) {
      scheduleReconnect();
      return;
    }
    state.ws = ws;
    ws.onopen = function () {
      state.wsOpen = true;
      state.reconnectAttempts = 0;
      // 每次连上都重新等一遍补发。断线重连时几何其实还是对的，但"对不对"
      // 不该靠这种巧合——统一等 synced，只有一条路，也就只有一种时序。
      state.syncing = true;
      // 每次连上都要重新握手：ready 是"这一台 broker 已经看到我画出画面"的
      // 信号，而 broker 的 ready 标志随进程生死。不重置的话，一个长开的标签页
      // 只在首次加载时发过一次 ready，broker 重启后就永远等不到——ui_ready
      // 一直是 false，而画面其实好好的。假警报比不报警更糟：报久了就没人看了。
      state.firstFrameSent = false;
      wakeStageLoops();
      if (els.syncSessionRecords) els.syncSessionRecords();
      // 第一条消息就自报家门。放在 layout 之前，broker 才能在收到任何几何
      // 之前就知道对面是谁——否则它只能等第一份 layout 到了再判断该不该收，
      // 而 /status 在这段空窗期里说不出连着的是哪块荧幕。
      send({
        t: "identify",
        contentId: CONFIG.contentId,
        instanceId: CONFIG.instanceId,
        uiVersion: CONFIG.uiVersion,
        role: ROLE
      });
      sendLayout();
    };
    ws.onmessage = onMessage;
    ws.onclose = function () {
      state.wsOpen = false;
      scheduleReconnect();
    };
    ws.onerror = function () { ws.close(); };
  }

  /* ── 屏蔽真实鼠标/键盘：这是显示器，不是控制台 ── */
  function blockInput() {
    ["mousedown", "mouseup", "click", "dblclick", "contextmenu",
     "wheel", "keydown", "keyup", "keypress", "selectstart", "dragstart"
    ].forEach(function (type) {
      window.addEventListener(type, function (e) {
        // 语音花瓣监听器热键（右 Alt 按住说话 / 双击右 Ctrl 持续监听）始终放行。
        if ((type === "keydown" || type === "keyup") &&
            (e.code === "AltRight" || e.code === "ControlRight")) {
          return;
        }
        // 人类输入行：允许人在右下角对话面板输入。
        if (els.humanInput && !els.humanInput.hidden &&
            e.target && els.humanInput.contains(e.target)) return;
        // 「启用声音」按钮同理：浏览器只认人真的点过一下才肯放声音。
        if (els.soundUnlock && !els.soundUnlock.hidden &&
            e.target && els.soundUnlock.contains(e.target)) return;
        // 静默折叠条（「恢复声音与字幕」按钮）：安静模式下放行点击，一键恢复播报并同步外层顶栏。
        if (els.captionSilentBar && !els.captionSilentBar.hidden &&
            ROLE !== "camera" &&
            e.target && els.captionSilentBar.contains(e.target)) return;
        // 浏览器工具栏上的「人工接管」与「弹出真窗过检」按钮：始终放行点击。
        if (els.browserHumanControls && !els.browserHumanControls.hidden &&
            e.target && els.browserHumanControls.contains(e.target)) return;
        // 底部 Dock 栏图标：允许点击切换激活/聚焦窗口并反向同步外层工具条。
        if (els.dock && ROLE !== "camera" &&
            e.target && els.dock.contains(e.target)) return;
        // 开启「人工接管」时，放行虚拟浏览器画布、标签条及桥接输入框上的键鼠事件。
        if (state.takeover && ROLE !== "camera") {
          if (e.target && (e.target === els.canvas || e.target === els.imeInput ||
              (els.tabStrip && els.tabStrip.contains(e.target)))) {
            return;
          }
          if (type === "keydown" || type === "keyup" || type === "keypress") {
            return;
          }
        }
        e.preventDefault(); e.stopPropagation();
      }, { capture: true, passive: false });
    });
  }

  /* ── 浏览器双档人工操作：窗格直接透传 + 弹出真窗过检 ── */
  function syncTakeoverUI() {
    if (ROLE === "camera") return;
    var tBtn = els.takeoverBtn,
        hBtn = els.headfulBtn,
        banner = els.takeoverBanner;
    if (tBtn) {
      tBtn.classList.toggle("active", !!state.takeover);
      tBtn.textContent = state.takeover ? "退出接管" : "人工接管";
    }
    if (els.canvas) {
      els.canvas.classList.toggle("takeover", !!state.takeover);
    }
    if (els.winBrowser) {
      els.winBrowser.classList.toggle("takeover-active", !!state.takeover);
    }
    if (els.vcursor) {
      els.vcursor.style.opacity = state.takeover ? "0" : "";
    }
    if (hBtn) {
      hBtn.disabled = !!state.actorSwitching;
      if (state.actorSwitching) {
        hBtn.classList.remove("active");
        hBtn.textContent = state.actorHeadless ? "正在切回窗格…" : "正在弹出真窗…";
      } else if (!state.actorHeadless) {
        hBtn.classList.add("active");
        hBtn.textContent = "切回虚拟窗格";
      } else {
        hBtn.classList.remove("active");
        hBtn.textContent = "弹出真窗过检";
      }
    }
    if (banner) {
      if (state.actorModeError) {
        banner.hidden = false;
        banner.classList.remove("headful-mode");
        banner.textContent = "切换窗口模式失败：" + state.actorModeError;
      } else if (state.actorSwitching) {
        banner.hidden = false;
        banner.classList.toggle("headful-mode", !state.actorHeadless);
        banner.textContent = state.actorHeadless
          ? "正在收回真实窗口并恢复虚拟窗格（登录态自动保留）…"
          : "正在弹出同配置目录的真实浏览器窗口，请稍候…";
      } else if (!state.actorHeadless) {
        banner.hidden = false;
        banner.classList.add("headful-mode");
        banner.textContent = "已弹出真实浏览器窗口：请在真窗完成验证或登录，关窗或点右上角「切回虚拟窗格」自动带回登录态";
      } else if (state.takeover) {
        banner.hidden = false;
        banner.classList.remove("headful-mode");
        banner.textContent = "人工接管中：点击输入框打字，按回车或点网页按钮提交；操作完点右上角「退出接管」交回 Agent";
      } else {
        banner.hidden = true;
        banner.textContent = "";
      }
    }
  }

  function applyBrowserMode(msg) {
    var prevTakeover = !!state.takeover;
    if (typeof msg.headless === "boolean") state.actorHeadless = msg.headless;
    if (typeof msg.takeover === "boolean") {
      state.takeover = msg.takeover;
      if (els.imeInput && ROLE !== "camera") {
        if (state.takeover && !document.hidden && window.innerWidth > 0 && window.innerHeight > 0) {
          els.imeInput.focus({ preventScroll: true });
        } else {
          els.imeInput.blur();
        }
      }
    }
    state.actorSwitching = !!msg.switching;
    state.actorModeError = msg.error || null;
    syncTakeoverUI();
    if (!!state.takeover !== prevTakeover) {
      notifyParentState({ mode: state.takeover ? "takeover" : "observe" });
    }
  }

  function setupBrowserTakeover() {
    var ctrls = $("browser-human-controls"),
        tBtn = $("browser-takeover-btn"),
        hBtn = $("browser-headful-btn"),
        ime = $("browser-ime-input"),
        banner = $("browser-takeover-banner");
    els.browserHumanControls = ctrls;
    els.takeoverBtn = tBtn;
    els.headfulBtn = hBtn;
    els.imeInput = ime;
    els.takeoverBanner = banner;

    if (ROLE === "camera") {
      if (ctrls) ctrls.hidden = true;
      if (banner) banner.hidden = true;
      return;
    }

    function setTakeover(on, opts) {
      var next = !!on;
      var changed = state.takeover !== next;
      state.takeover = next;
      syncTakeoverUI();
      send({ t: "human.takeover", on: state.takeover, win: "browser" });
      if (state.takeover) {
        if (!state.open.browser) {
          openWin("browser", 0);
        }
        if (state.focus !== "browser") {
          applyFocus("browser");
        }
        if (ime) ime.focus({ preventScroll: true });
      } else if (ime) {
        ime.blur();
      }
      if (changed && !(opts && opts.silentParent)) {
        notifyParentState({ mode: state.takeover ? "takeover" : "observe" });
      }
    }
    els.setTakeover = setTakeover;

    if (tBtn) {
      tBtn.addEventListener("click", function (e) {
        e.preventDefault();
        e.stopPropagation();
        setTakeover(!state.takeover);
      });
    }

    if (hBtn) {
      hBtn.addEventListener("click", function (e) {
        e.preventDefault();
        e.stopPropagation();
        if (state.actorSwitching) return;
        var targetHeadless = !state.actorHeadless;
        state.actorHeadless = targetHeadless;
        state.actorSwitching = true;
        state.actorModeError = null;
        syncTakeoverUI();
        send({ t: "human.browser_mode", headless: targetHeadless });
      });
    }

    if (els.tabStrip) {
      els.tabStrip.addEventListener("click", function (e) {
        if (!state.takeover) return;
        var tabEl = e.target && e.target.closest ? e.target.closest(".tab") : null;
        if (!tabEl) return;
        var tabs = els.tabStrip.querySelectorAll(".tab");
        for (var i = 0; i < tabs.length; i++) {
          if (tabs[i] === tabEl) {
            send({ t: "human.tab", index: i });
            break;
          }
        }
      });
    }

    function canvasToPage(e) {
      var r = els.canvas.getBoundingClientRect();
      var fw = state.frameW || els.canvas.width || 1280;
      var fh = state.frameH || els.canvas.height || 800;
      if (!r.width || !r.height) return { x: 0, y: 0 };
      var x = Math.round(Math.max(0, Math.min(fw, (e.clientX - r.left) / r.width * fw)));
      var y = Math.round(Math.max(0, Math.min(fh, (e.clientY - r.top) / r.height * fh)));
      return { x: x, y: y };
    }

    function mouseBtnName(b) {
      return b === 2 ? "right" : b === 1 ? "middle" : "left";
    }

    var lastMoveAt = 0;
    if (els.canvas) {
      els.canvas.addEventListener("mousedown", function (e) {
        if (!state.takeover) return;
        e.preventDefault();
        e.stopPropagation();
        if (state.focus !== "browser") {
          applyFocus("browser");
          send({ t: "human.focus", win: "browser" });
        }
        if (ime) ime.focus({ preventScroll: true });
        var pt = canvasToPage(e);
        send({
          t: "human.mouse",
          kind: "mousePressed",
          x: pt.x,
          y: pt.y,
          button: mouseBtnName(e.button),
          clickCount: e.detail || 1
        });
      });

      els.canvas.addEventListener("mouseup", function (e) {
        if (!state.takeover) return;
        e.preventDefault();
        e.stopPropagation();
        if (ime) ime.focus({ preventScroll: true });
        var pt = canvasToPage(e);
        send({
          t: "human.mouse",
          kind: "mouseReleased",
          x: pt.x,
          y: pt.y,
          button: mouseBtnName(e.button),
          clickCount: e.detail || 1
        });
      });

      els.canvas.addEventListener("mousemove", function (e) {
        if (!state.takeover) return;
        var now = Date.now();
        if (now - lastMoveAt < 35) return;
        lastMoveAt = now;
        var pt = canvasToPage(e);
        send({
          t: "human.mouse",
          kind: "mouseMoved",
          x: pt.x,
          y: pt.y,
          button: (e.buttons & 1) ? "left" : (e.buttons & 2) ? "right" : "none"
        });
      });

      els.canvas.addEventListener("wheel", function (e) {
        if (!state.takeover) return;
        e.preventDefault();
        e.stopPropagation();
        var pt = canvasToPage(e);
        send({
          t: "human.mouse",
          kind: "mouseWheel",
          x: pt.x,
          y: pt.y,
          deltaX: Math.round(e.deltaX || 0),
          deltaY: Math.round(e.deltaY || 0)
        });
      }, { passive: false });

      els.canvas.addEventListener("contextmenu", function (e) {
        if (!state.takeover) return;
        e.preventDefault();
        e.stopPropagation();
      });
    }

    var composing = false;
    if (ime) {
      ime.addEventListener("compositionstart", function () {
        composing = true;
      });
      ime.addEventListener("compositionend", function (e) {
        composing = false;
        var text = (e && e.data) || ime.value;
        ime.value = "";
        if (state.takeover && text) {
          send({ t: "human.text", text: text });
        }
      });
      ime.addEventListener("input", function () {
        if (composing) return;
        var text = ime.value;
        ime.value = "";
        if (state.takeover && text) {
          send({ t: "human.text", text: text });
        }
      });
    }

    window.addEventListener("paste", function (e) {
      if (!state.takeover) return;
      if (els.humanInput && els.humanInput.contains(document.activeElement)) return;
      e.preventDefault();
      e.stopPropagation();
      var cd = e.clipboardData || window.clipboardData;
      var text = cd ? cd.getData("text/plain") : "";
      if (ime) ime.value = "";
      if (text) {
        send({ t: "human.text", text: text });
      }
    }, true);

    var SPECIAL_KEYS = {
      Enter: 1, Tab: 1, Escape: 1, Backspace: 1, Delete: 1,
      ArrowUp: 1, ArrowDown: 1, ArrowLeft: 1, ArrowRight: 1,
      Home: 1, End: 1, PageUp: 1, PageDown: 1
    };

    window.addEventListener("keydown", function (e) {
      if (!state.takeover) return;
      if (els.humanInput && els.humanInput.contains(e.target)) return;
      if (e.isComposing || composing) return;

      if ((e.metaKey || e.ctrlKey) && !e.altKey) {
        var k = (e.key || "").toLowerCase();
        if (k === "a") {
          e.preventDefault();
          e.stopPropagation();
          send({ t: "human.edit", action: "selectAll" });
          return;
        }
        if (k === "v") {
          if (ime && document.activeElement !== ime) {
            ime.focus({ preventScroll: true });
          }
          return;
        }
        return;
      }

      if (SPECIAL_KEYS[e.key]) {
        e.preventDefault();
        e.stopPropagation();
        send({ t: "human.key", key: e.key });
        return;
      }

      if (ime && document.activeElement !== ime && e.key && e.key.length === 1 &&
          !e.ctrlKey && !e.metaKey && !e.altKey) {
        e.preventDefault();
        e.stopPropagation();
        send({ t: "human.text", text: e.key });
        ime.focus({ preventScroll: true });
      }
    }, true);

    syncTakeoverUI();
  }

  /* ── 右下角「透明区域输入框 + 小花朵」（#human-input） ──
     始终位于虚拟桌面右下角（录制机位 ROLE==="camera" 除外）：
     - 输入区为轻盈通透的透明/毛玻璃胶囊输入框（#hi-input-bar），不遮挡桌面画面，不保留冗长聊天记录面板；
     - 右侧小花朵（#petal-listener）点击可展开/收起透明输入框，并在活跃会话绑定时呈现柔和呼吸光晕，
       同时保留按住右 Alt 说话 / 双击右 Ctrl 持续监听的语音控制；
     - 默认从后端 /api/workbench/desktop-voice/active-session 与 localStorage 双向恢复绑定会话，
       除非 URL 显式传 ?session=...（如「创建配方」场景），确保整页刷新不丢会话。 */
  var DIRECTOR_SID_STORAGE_KEY = "frago_desktop_director_sid";

  function persistDirectorSessionId(nextSid) {
    var clean = typeof nextSid === "string" ? nextSid.trim() : "";
    if (!clean) return;
    try {
      localStorage.setItem(DIRECTOR_SID_STORAGE_KEY, clean);
    } catch (e) {}
  }

  function clearDirectorSessionId() {
    try {
      localStorage.removeItem(DIRECTOR_SID_STORAGE_KEY);
    } catch (e) {}
  }

  function notifyParentSession(nextSid, opts) {
    try {
      if (window.parent && window.parent !== window) {
        window.parent.postMessage({
          type: "frago:desktop-session",
          sessionId: nextSid || null,
          agent: (opts && opts.agent) || state.selectedAgent || null,
          reset: !!(opts && opts.reset)
        }, "*");
      }
    } catch (e) {}
  }

  function humanInputTarget() {
    var q = location.search;
    if (/[?&]userInput=(false|0)(&|$)/.test(q)) return null;
    var m = q.match(/[?&]session=([^&]+)/);
    if (m) {
      var sid = m[1];
      try { sid = decodeURIComponent(m[1]); } catch (e) { sid = m[1]; }
      persistDirectorSessionId(sid);
      return sid;
    }
    try {
      var cachedSid = localStorage.getItem(DIRECTOR_SID_STORAGE_KEY);
      if (cachedSid && typeof cachedSid === "string" && cachedSid.trim()) {
        return cachedSid.trim();
      }
    } catch (e) {}
    return null;
  }

  var HI_I18N = {
    zh: {
      barAria: "文字输入",
      panelTitle: "文字输入",
      triggerLabel: "输入",
      triggerOpenAria: "打开文字输入",
      triggerCloseAria: "收起文字输入",
      triggerOpenTitle: "文字输入",
      triggerCloseTitle: "收起文字输入",
      collapseTitle: "收起输入框",
      resetLabel: "重置",
      resetConfirm: "确认重置？",
      resetDoing: "重置中…",
      resetTitle: "重置当前桌面与对话",
      resetConfirmTitle: "再次点击立即重置桌面（3 秒后自动取消）",
      resetAria: "重置桌面",
      placeholderActive: "说一句话…（回车发送，Shift+回车换行）",
      placeholderReadonly: "只读状态，暂不可输入",
      sendLabel: "发送",
      sendTitle: "发送",
      sendAria: "发送",
      sendQueueing: "发送中…",
      statusQueued: "已发送，正在按你的补充继续处理",
      statusResetDone: "桌面已重置，新会话已就绪",
      statusFailedPrefix: "发送失败：",
      flowerAria: "点击开口说话",
      flowerTitle: "点击开口说话 · 长按对讲 · 双击 Esc 停止",
      voiceMissingHint: "未找到语音识别连接：请前往 WebUI「设置 → 常规」配置语音识别连接"
    },
    en: {
      barAria: "Text input",
      panelTitle: "Text input",
      triggerLabel: "Type",
      triggerOpenAria: "Open text input",
      triggerCloseAria: "Hide text input",
      triggerOpenTitle: "Text input",
      triggerCloseTitle: "Hide text input",
      collapseTitle: "Collapse input",
      resetLabel: "Reset",
      resetConfirm: "Confirm?",
      resetDoing: "Resetting…",
      resetTitle: "Reset desktop and start a new session",
      resetConfirmTitle: "Click again within 3s to confirm reset",
      resetAria: "Reset desktop",
      placeholderActive: "Say something… (Enter to send, Shift+Enter for newline)",
      placeholderReadonly: "Read-only view",
      sendLabel: "Send",
      sendTitle: "Send",
      sendAria: "Send",
      sendQueueing: "Sending…",
      statusQueued: "Sent — continuing with your update",
      statusResetDone: "Desktop reset · ready",
      statusFailedPrefix: "Failed to send: ",
      flowerAria: "Click to speak",
      flowerTitle: "Click to speak · Hold to talk · Double-tap Esc to stop",
      voiceMissingHint: "Speech recognition not configured: open Settings → General to set it up"
    }
  };

  function resolveUiLang() {
    var m = location.search.match(/[?&]lang=([^&]+)/);
    if (m) {
      var qLang = decodeURIComponent(m[1]).toLowerCase();
      if (qLang.indexOf("zh") === 0) return "zh";
      if (qLang.indexOf("en") === 0) return "en";
    }
    try {
      var stored = localStorage.getItem("language");
      if (stored && stored.toLowerCase().indexOf("zh") === 0) return "zh";
      if (stored && stored.toLowerCase().indexOf("en") === 0) return "en";
    } catch (e) {}
    try {
      if (window.parent && window.parent !== window) {
        var pStored = window.parent.localStorage.getItem("language");
        if (pStored && pStored.toLowerCase().indexOf("zh") === 0) return "zh";
        if (pStored && pStored.toLowerCase().indexOf("en") === 0) return "en";
      }
    } catch (e) {}
    return "en";
  }

  function setupHumanInput() {
    var box = $("human-input");
    if (!box) return;
    els.humanInput = box;
    var q = location.search;
    if (ROLE === "camera" || /[?&]userInput=(false|0)(&|$)/.test(q)) {
      box.hidden = true;
      box.style.display = "none";
      return;
    }
    box.hidden = false;

    var inputBar = $("hi-input-bar"),
        panelTitle = $("hi-panel-title"),
        triggerBtn = $("hi-trigger"),
        triggerLabel = $("hi-trigger-label"),
        collapseBtn = $("hi-collapse"),
        resetBtn = $("hi-reset"),
        resetLabel = $("hi-reset-label"),
        text = $("hi-text"),
        sendBtn = $("hi-send"),
        sendLabel = $("hi-send-label"),
        toast = $("hi-toast"),
        toastText = $("hi-toast-text"),
        petalListener = $("petal-listener");

    var sid = humanInputTarget();
    var inputAllowed = (ROLE !== "camera") && !(/[?&]userInput=(false|0)(&|$)/.test(q));
    var hasExplicitSession = /[?&]session=([^&]+)/.test(q);
    var hasRestoredSession = false;
    var userSentThisLoad = false;
    var isInputOpen = false;
    var isSending = false;
    var isComposing = false;
    var compositionEndTimer = null;
    var currentLang = resolveUiLang();
    var resetConfirming = false;
    var resetDoing = false;
    var resetTimer = null;
    var toastTimer = null;
    var pendingPollTimer = null;

    box.dataset.sessionId = sid || "";
    if (sid) notifyParentSession(sid);

    function tr(key) {
      var pack = HI_I18N[currentLang] || HI_I18N.en;
      return pack[key] || HI_I18N.en[key] || "";
    }

    function setSessionActive(active) {
      var on = !!active && !!sid;
      box.dataset.sessionActive = on ? "true" : "false";
    }

    function renderSessionTag() {
      // 方案 A 弱化普通输入面板：不再在右下角展示绿点与 8 位工程会话编号
    }

    function showToast(message, opts) {
      if (!toast || !toastText) return;
      var msg = String(message || "").trim();
      if (!msg) return;
      opts = opts || {};
      if (toastTimer) {
        clearTimeout(toastTimer);
        toastTimer = null;
      }
      toast.classList.toggle("is-error", !!opts.bad);
      toast.classList.toggle("is-voice", !!opts.voice);
      toastText.textContent = msg;
      toast.hidden = false;
      var life = typeof opts.ms === "number" ? opts.ms : (opts.bad ? 4800 : 2600);
      if (life > 0) {
        toastTimer = setTimeout(function () {
          toast.hidden = true;
          toastTimer = null;
        }, life);
      }
    }

    function syncResetBtnUI() {
      if (!resetBtn) return;
      resetBtn.classList.toggle("confirming", !!resetConfirming);
      resetBtn.classList.toggle("resetting", !!resetDoing);
      resetBtn.disabled = !!resetDoing;
      resetBtn.setAttribute("aria-label", tr("resetAria"));
      if (resetDoing) {
        if (resetLabel) resetLabel.textContent = tr("resetDoing");
        resetBtn.title = tr("resetDoing");
      } else if (resetConfirming) {
        if (resetLabel) resetLabel.textContent = tr("resetConfirm");
        resetBtn.title = tr("resetConfirmTitle");
      } else {
        if (resetLabel) resetLabel.textContent = tr("resetLabel");
        resetBtn.title = tr("resetTitle");
      }
    }

    function clearResetConfirm() {
      if (resetTimer) {
        clearTimeout(resetTimer);
        resetTimer = null;
      }
      if (resetConfirming) {
        resetConfirming = false;
        syncResetBtnUI();
      }
    }

    function resetStageLocal() {
      // 1. 撤下全屏幻灯、贴纸栏、浮层标注、字幕与正在播放的语音
      applySlide({ url: null, ms: 0 });
      hideStrap();
      clearOverlay();
      stopSpeech();
      liveCaptions().forEach(dropCaption);
      // 2. 退出人工接管并复位浏览器为空白起始页状态
      var prevTakeover = !!state.takeover;
      state.takeover = false;
      state.actorSwitching = false;
      state.actorModeError = null;
      syncTakeoverUI();
      if (prevTakeover) {
        notifyParentState({ mode: "observe" });
      }
      applyActorState(false);
      // 3. 恢复四扇窗口出厂开关、默认几何与焦点（终端缓冲由 broker 重建 tmux 后全量覆盖）
      closeWin("image", 0);
      closeWin("video", 0);
      openWin("term", 0);
      openWin("browser", 0);
      state.geom.term = { x: 120, y: 90, w: 900, h: 560 };
      applyGeom("term", state.geom.term, 260);
      applyFocus("term", ["term", "browser", "image", "video"]);
      sendLayout();
    }

    function syncSendBtnState() {
      if (!sendBtn) return;
      var hasContent = !!(text && text.value && text.value.trim());
      sendBtn.disabled = !inputAllowed || isSending || !hasContent;
      sendBtn.title = isSending ? tr("sendQueueing") : tr("sendTitle");
      sendBtn.setAttribute("aria-label", isSending ? tr("sendQueueing") : tr("sendAria"));
      if (sendLabel) sendLabel.textContent = isSending ? tr("sendQueueing") : tr("sendLabel");
    }

    var MAX_TA_HEIGHT = 108;
    function autoGrowInput() {
      if (!text) return;
      var hasContent = !!(text.value && text.value.trim());
      box.classList.toggle("has-text", hasContent);
      syncSendBtnState();
      if (!text.value) {
        text.style.height = "24px";
        text.style.overflowY = "hidden";
        return;
      }
      text.style.height = "auto";
      var sh = text.scrollHeight || 0;
      var nextH = Math.max(24, Math.min(sh, MAX_TA_HEIGHT));
      text.style.height = nextH + "px";
      text.style.overflowY = sh > MAX_TA_HEIGHT ? "auto" : "hidden";
    }

    function setExpanded(open, focusInput) {
      isInputOpen = !!open;
      box.dataset.mode = isInputOpen ? "open" : "collapsed";
      if (inputBar) inputBar.setAttribute("aria-hidden", isInputOpen ? "false" : "true");
      if (triggerBtn) {
        triggerBtn.classList.toggle("is-open", isInputOpen);
        triggerBtn.setAttribute("aria-expanded", isInputOpen ? "true" : "false");
        triggerBtn.setAttribute("aria-label", isInputOpen ? tr("triggerCloseAria") : tr("triggerOpenAria"));
        triggerBtn.title = isInputOpen ? tr("triggerCloseTitle") : tr("triggerOpenTitle");
      }
      if (isInputOpen) autoGrowInput();
      if (focusInput && isInputOpen && inputAllowed && text && !text.disabled &&
          !document.hidden && window.innerWidth > 0 && window.innerHeight > 0) {
        text.focus();
      }
    }

    function applyHumanInputLang() {
      currentLang = resolveUiLang();
      document.documentElement.lang = currentLang;
      if (inputBar) inputBar.setAttribute("aria-label", tr("barAria"));
      if (panelTitle) panelTitle.textContent = tr("panelTitle");
      if (triggerLabel) triggerLabel.textContent = tr("triggerLabel");
      if (triggerBtn) {
        triggerBtn.setAttribute("aria-label", isInputOpen ? tr("triggerCloseAria") : tr("triggerOpenAria"));
        triggerBtn.title = isInputOpen ? tr("triggerCloseTitle") : tr("triggerOpenTitle");
      }
      if (collapseBtn) {
        collapseBtn.title = tr("collapseTitle");
        collapseBtn.setAttribute("aria-label", tr("collapseTitle"));
      }
      if (petalListener) {
        petalListener.setAttribute("aria-label", tr("flowerAria"));
        petalListener.title = tr("flowerTitle");
        petalListener.setAttribute("data-asr-missing-hint", tr("voiceMissingHint"));
      }
      renderSessionTag();
      if (!inputAllowed) {
        if (text) text.placeholder = tr("placeholderReadonly");
      } else {
        if (text) text.placeholder = tr("placeholderActive");
      }
      syncSendBtnState();
      syncResetBtnUI();
    }

    var skillSent = false;
    var lastSeq = 0;
    var syncingRecords = false;
    var activeSessionReqSeq = 0;

    function stopPendingPoll() {
      if (pendingPollTimer) {
        clearTimeout(pendingPollTimer);
        pendingPollTimer = null;
      }
    }

    function applyBoundSession(nextSid, opts) {
      var clean = typeof nextSid === "string" ? nextSid.trim() : "";
      if (clean !== (sid || "")) {
        lastSeq = 0;
      }
      sid = clean || null;
      if (sid) {
        persistDirectorSessionId(sid);
        box.dataset.sessionId = sid;
        hasRestoredSession = true;
        skillSent = true;
        setSessionActive(true);
      } else {
        clearDirectorSessionId();
        box.dataset.sessionId = "";
        hasRestoredSession = false;
        skillSent = false;
        setSessionActive(false);
      }
      renderSessionTag();
      syncSendBtnState();
      notifyParentSession(sid, opts);
    }

    function pollPendingHandle(handle, expectedAgent) {
      stopPendingPoll();
      var attempts = 0;
      function step() {
        if (expectedAgent && state.selectedAgent && state.selectedAgent !== expectedAgent) return;
        attempts++;
        fetch("/api/workbench/sessions/pending/" + encodeURIComponent(handle))
          .then(function (r) { return r.ok ? r.json() : null; })
          .then(function (launch) {
            if (!launch) return;
            if (launch.session_id) {
              applyBoundSession(launch.session_id, { agent: launch.agent || state.selectedAgent });
              syncSessionRecords();
              return;
            }
            if (!launch.error && !launch.finished && attempts < 40) {
              pendingPollTimer = setTimeout(step, 700);
            }
          })
          .catch(function () {
            if (attempts < 40) pendingPollTimer = setTimeout(step, 1000);
          });
      }
      pendingPollTimer = setTimeout(step, 600);
    }

    function performStageReset() {
      clearResetConfirm();
      stopPendingPoll();
      activeSessionReqSeq++;
      resetDoing = true;
      syncResetBtnUI();
      var oldSid = sid;
      resetStageLocal();
      send({ t: "human.reset", sessionId: oldSid || "" });

      // 通知 8093 服务端一并销毁后台旧主操作员会话进程与旁路语音守护线程
      var stopTarget = encodeURIComponent(oldSid || "__stage_reset__");
      fetch("/api/workbench/sessions/" + stopTarget + "/stop", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ force: true, stage_reset: true })
      }).catch(function () {});

      hasExplicitSession = false;
      userSentThisLoad = false;
      lastSeq = 0;
      if (/[?&]session=/.test(location.search) && window.history && window.history.replaceState) {
        var nextSearch = location.search.replace(/([?&]session=)[^&]+/, "").replace(/[?&]$/, "");
        window.history.replaceState(null, "", location.pathname + nextSearch + location.hash);
      }
      applyBoundSession(null, { reset: true, agent: state.selectedAgent });
      if (text) {
        text.value = "";
        text.disabled = !inputAllowed;
        autoGrowInput();
      }
      showToast(tr("statusResetDone"));

      setTimeout(function () {
        resetDoing = false;
        syncResetBtnUI();
      }, 420);
    }

    els.onStageReset = function () {
      resetStageLocal();
      if (resetDoing) {
        resetDoing = false;
        syncResetBtnUI();
      }
    };

    if (resetBtn) {
      resetBtn.addEventListener("click", function (e) {
        e.stopPropagation();
        if (resetDoing) return;
        if (!resetConfirming) {
          resetConfirming = true;
          syncResetBtnUI();
          if (resetTimer) clearTimeout(resetTimer);
          resetTimer = setTimeout(function () {
            resetConfirming = false;
            resetTimer = null;
            syncResetBtnUI();
          }, 3000);
          return;
        }
        performStageReset();
      });
    }

    window.addEventListener("storage", function (e) {
      if (!e || !e.key || e.key === "language") {
        applyHumanInputLang();
      }
    });

    if (!inputAllowed) {
      setSessionActive(false);
      if (text) text.disabled = true;
      if (sendBtn) sendBtn.disabled = true;
      applyHumanInputLang();
      setExpanded(false);
      return;
    }

    setSessionActive(hasExplicitSession);
    if (text) text.disabled = false;
    autoGrowInput();
    applyHumanInputLang();
    setExpanded(false);

    if (triggerBtn) {
      triggerBtn.addEventListener("click", function (e) {
        e.preventDefault();
        e.stopPropagation();
        if (!inputAllowed) return;
        setExpanded(!isInputOpen, true);
      });
    }
    if (collapseBtn) {
      collapseBtn.addEventListener("click", function (e) {
        e.preventDefault();
        e.stopPropagation();
        setExpanded(false, false);
      });
    }

    function syncSessionRecords() {
      if (!isStageVisible()) return;
      if (resolveUiLang() !== currentLang) {
        applyHumanInputLang();
      }
      if (!sid || syncingRecords) return;
      if (!state.wsOpen && !skillSent && lastSeq === 0 && !hasExplicitSession && !hasRestoredSession) return;
      syncingRecords = true;
      var url = "/api/workbench/sessions/" + encodeURIComponent(sid) +
                "/records?after=" + (lastSeq + 1) + "&limit=100";
      fetch(url).then(function (r) {
        if (!r.ok) return [];
        return r.json().catch(function () { return []; });
      }).then(function (records) {
        if (!Array.isArray(records) || !records.length) return;
        for (var i = 0; i < records.length; i++) {
          var rec = records[i];
          var seq = typeof rec.seq === "number" ? rec.seq : 0;
          if (seq > lastSeq) lastSeq = seq;
          if (rec.kind === "user.say" || rec.kind === "agent.say") {
            skillSent = true;
          }
        }
        if (lastSeq > 0 || skillSent) {
          setSessionActive(true);
        }
      }).catch(function () {
        // 会话尚未创建或网络瞬断时静默等待下一轮同步
      }).then(function () {
        syncingRecords = false;
      });
    }

    function queryActiveSessionForAgent(targetAgent, forceSwitch) {
      var reqSeq = ++activeSessionReqSeq;
      var req = targetAgent
        ? fetch("/api/workbench/desktop-voice/active-session?agent=" + encodeURIComponent(targetAgent))
        : fetch("/api/workbench/desktop-voice/active-session");
      req
        .then(function (r) {
          if (!r.ok) return null;
          return r.json().catch(function () { return null; });
        })
        .then(function (res) {
          if (reqSeq !== activeSessionReqSeq) return;
          if (!res) {
            if (!forceSwitch) syncSessionRecords();
            return;
          }
          if (targetAgent && state.selectedAgent && state.selectedAgent !== targetAgent) {
            return;
          }
          if (res.agent && !state.selectedAgent) {
            state.selectedAgent = res.agent;
            notifyParentState({ agent: res.agent });
          }
          if (res && res.restored && res.session_id) {
            if (!userSentThisLoad) {
              applyBoundSession(res.session_id, { agent: res.agent || state.selectedAgent });
              syncSessionRecords();
            } else if (forceSwitch) {
              applyBoundSession(res.session_id, { agent: res.agent || state.selectedAgent });
              syncSessionRecords();
            }
          } else {
            if (forceSwitch || !userSentThisLoad) {
              applyBoundSession(null, { agent: res.agent || state.selectedAgent });
            }
          }
        })
        .catch(function () {
          if (!forceSwitch) syncSessionRecords();
        });
    }

    els.switchDesktopAgent = function (nextAgent) {
      var clean = typeof nextAgent === "string" ? nextAgent.trim() : "";
      if (!clean) return;
      var changed = state.selectedAgent !== clean;
      state.selectedAgent = clean;
      if (els.stage) els.stage.dataset.agent = clean;
      if (changed) {
        stopPendingPoll();
        hasExplicitSession = false;
        applyBoundSession(null, { agent: clean });
        queryActiveSessionForAgent(clean, true);
      } else {
        renderSessionTag();
      }
    };

    els.syncSessionRecords = syncSessionRecords;
    if (!hasExplicitSession) {
      queryActiveSessionForAgent(state.selectedAgent, false);
    } else {
      syncSessionRecords();
    }
    setInterval(syncSessionRecords, 2500);

    function submit() {
      var line = text.value.trim();
      if (!line || isSending) return;
      userSentThisLoad = true;
      isSending = true;
      syncSendBtnState();
      fetch("/api/workbench/desktop-voice/dispatch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          text: line,
          session_id: sid || null,
          agent: state.selectedAgent || null
        })
      }).then(function (r) {
        return r.json().catch(function () { return {}; }).then(function (body) {
          if (!r.ok) throw new Error(body.detail || ("HTTP " + r.status));
          return body;
        });
      }).then(function (res) {
        if (res && res.agent) {
          state.selectedAgent = res.agent;
        }
        if (res && res.session_id) {
          applyBoundSession(res.session_id, { agent: (res && res.agent) || state.selectedAgent });
        } else if (res && res.handle) {
          pollPendingHandle(res.handle, (res && res.agent) || state.selectedAgent);
        }
        skillSent = true;
        hasRestoredSession = true;
        setSessionActive(!!sid);
        text.value = "";
        autoGrowInput();
        showToast(tr("statusQueued"));
        syncSessionRecords();
      }).catch(function (err) {
        showToast(tr("statusFailedPrefix") + (err && err.message ? err.message : String(err)), { bad: true });
      }).then(function () {
        isSending = false;
        syncSendBtnState();
        if (!document.hidden && window.innerWidth > 0 && window.innerHeight > 0) {
          text.focus();
        }
      });
    }
    sendBtn.addEventListener("click", submit);
    text.addEventListener("input", autoGrowInput);
    text.addEventListener("compositionstart", function () {
      if (compositionEndTimer) {
        clearTimeout(compositionEndTimer);
        compositionEndTimer = null;
      }
      isComposing = true;
    });
    text.addEventListener("compositionend", function () {
      if (compositionEndTimer) clearTimeout(compositionEndTimer);
      // 延迟一帧释放，吞掉中文输入法在部分浏览器下紧随 compositionend 派发的尾随 Enter keydown
      compositionEndTimer = setTimeout(function () {
        isComposing = false;
        compositionEndTimer = null;
      }, 0);
      autoGrowInput();
    });
    text.addEventListener("keydown", function (e) {
      // 中文输入法候选上屏保护：组合输入期间或 keyCode===229 时绝不触发发送
      if (isComposing || e.isComposing || e.keyCode === 229) return;
      // Enter 或 Cmd/Ctrl+Enter 发送；Shift+Enter 换行
      if (e.key === "Enter" && !e.shiftKey && !e.altKey) {
        e.preventDefault();
        submit();
      }
    });

    /* ── 右下角彩色偏心花瓣开关与语音监听器 (#petal-listener) ──────────────────
       - 点击小花朵：展开/收起透明输入框；
       - 按住右 Alt (AltRight)：按住期间开始录音与动态花瓣监听，松开立即送 Groq Whisper ASR 并投喂 desktop-operator；
       - 双击右 Ctrl (ControlRight)：开启持续监听模式（VAD 自动切句送转写），再次双击右 Ctrl 关闭持续监听；
       - 监听期间：每片偏心花瓣围绕各自内部的偏心锚点平滑呼吸与音量律动，同时花瓣簇整体旋转。 */
    var petalDockRow = $("petal-dock-row"),
        petalRotor = $("petal-rotor"),
        petalNodes = petalRotor ? petalRotor.querySelectorAll(".petal") : [];

    var listenMode = "idle"; // "idle" | "ptt" | "continuous"
    var transcribingCount = 0;
    var lastCtrlRightDownAt = 0;
    var altRightHeld = false;

    var mediaStream = null;
    var mediaRecorder = null;
    var recordedChunks = [];
    var audioCtx = null;
    var analyser = null;
    var audioData = null;
    var currentRms = 0;

    // 持续监听 (continuous) 与 PTT 音频能量门限 / VAD 状态
    // 复盘并吸收 3D 桌宠语音识别首版 (TypeWit recording_service + voice_input_stream) 防噪机制：
    // 1. 自适应底噪跟踪 (noiseFloorRms) + 动态人声 RMS 门限 (getSpeechRmsThreshold)；
    // 2. 连续人声起音帧数 (vadOnsetFrames >= VAD_ONSET_MIN_FRAMES) 过滤单帧脉冲/鼠标键盘抖动；
    // 3. 累计有效发声时长 (vadVoicedMs >= VAD_MIN_VOICED_MS)、实际发声跨度 (vadLastVoiceAt - vadSpeechStartedAt >= VAD_MIN_SPEECH_SPAN_MS，不含静音尾音)、
    //    有效发声帧数 (vadVoiceFrames >= VAD_MIN_VOICE_FRAMES) 与峰值/均值 RMS 能量预检 (hasValidSpeechSegment)；
    // 4. 未达有效人声门限的静音切片或微弱声音抖动直接丢弃 (discardNextStop = true)，绝不往 ASR API 发送请求。
    var VAD_NOISE_FLOOR_INIT = 0.008;
    var VAD_SPEECH_RMS_MIN = 0.026;
    var VAD_PEAK_RMS_MIN = 0.036;
    var VAD_NOISE_MULTIPLIER = 2.8;
    var VAD_ONSET_MIN_FRAMES = 2;
    var VAD_MIN_VOICE_FRAMES = 5;
    var VAD_MIN_VOICED_MS = 180;
    var VAD_MIN_SPEECH_SPAN_MS = 220;
    var VAD_SILENCE_HOLD_MS = 880;
    var VAD_MAX_SPEECH_MS = 14000;
    var VAD_IDLE_ROLL_MS = 5000;
    var VAD_CONTINUOUS_IDLE_SLEEP_MS = 120000; // 连续静音 120 秒自动退回待命，防后台空转
    var VAD_ECHO_COOLDOWN_MS = 650;            // AI 停播后 650ms 残响保护窗
    var VAD_ECHO_ONSET_MIN_FRAMES = 5;         // AI 播报期需更强近场连续起音才允许打断
    var VAD_ECHO_PEAK_BARGE_IN_MIN = 0.115;    // AI 播报期强近场人声打断阈值
    var PTT_MIN_DURATION_MS = 300;
    var MIN_AUDIO_BLOB_BYTES = 1200;

    var noiseFloorRms = VAD_NOISE_FLOOR_INIT;
    var lastVadSampleAt = 0;
    var vadSpeaking = false;
    var vadOnsetFrames = 0;
    var vadCandidateStartedAt = 0;
    var vadSpeechStartedAt = 0;
    var vadLastVoiceAt = 0;
    var vadSegmentStartedAt = 0;
    var vadVoiceFrames = 0;
    var vadVoicedMs = 0;
    var vadVoiceRmsSum = 0;
    var vadPeakRms = 0;
    var vadSampleCount = 0;
    var vadTriggeredDuringAiSpeech = false;
    var discardNextStop = false;
    var continuousLastActivityAt = 0;
    var lastEscDownAt = 0;

    function isEchoGatingActive(nowMs) {
      var ts = nowMs || Date.now();
      var speaking = (typeof isAiSpeakingNow === "function") ? isAiSpeakingNow() : false;
      var lastEnd = (typeof speechState !== "undefined" && speechState && speechState.lastEndedAt)
        ? speechState.lastEndedAt
        : 0;
      return speaking || (lastEnd > 0 && (ts - lastEnd) <= VAD_ECHO_COOLDOWN_MS);
    }

    var WHISPER_HALLUCINATION_SET = {
      "thank you": 1,
      "thank you very much": 1,
      "thank you so much": 1,
      "thanks": 1,
      "thanks a lot": 1,
      "thanks for watching": 1,
      "thank you for watching": 1,
      "thanks for listening": 1,
      "thank you for listening": 1,
      "please subscribe": 1,
      "subscribe": 1,
      "like and subscribe": 1,
      "see you next time": 1,
      "bye": 1,
      "bye bye": 1,
      "bye-bye": 1,
      "goodbye": 1,
      "you": 1,
      "uh": 1,
      "um": 1,
      "hmm": 1,
      "hm": 1,
      "ah": 1,
      "eh": 1,
      "oh": 1,
      "subtitles by": 1,
      "captioned by": 1,
      "amara.org": 1,
      "amara org": 1,
      "mbc": 1,
      "谢谢观看": 1,
      "感谢观看": 1,
      "谢谢收看": 1,
      "感谢收看": 1,
      "谢谢大家观看": 1,
      "感谢大家观看": 1,
      "字幕由": 1,
      "字幕制作": 1,
      "优优独播剧场": 1
    };

    function getSpeechRmsThreshold() {
      var base = Math.max(VAD_SPEECH_RMS_MIN, Math.min(0.045, noiseFloorRms * VAD_NOISE_MULTIPLIER));
      var isContinuous = (typeof listenMode !== "undefined" && listenMode === "continuous");
      if (isContinuous && isEchoGatingActive(Date.now())) {
        return Math.max(base * 2.6, 0.095);
      }
      return base;
    }

    function resetVadSegmentStats(nowMs) {
      var ts = nowMs || Date.now();
      vadSpeaking = false;
      vadOnsetFrames = 0;
      vadCandidateStartedAt = 0;
      vadSpeechStartedAt = 0;
      vadLastVoiceAt = 0;
      vadSegmentStartedAt = ts;
      vadVoiceFrames = 0;
      vadVoicedMs = 0;
      vadVoiceRmsSum = 0;
      vadPeakRms = 0;
      vadSampleCount = 0;
      vadTriggeredDuringAiSpeech = false;
    }

    function hasValidSpeechSegment() {
      var actualSpeechSpan = Math.max(0, vadLastVoiceAt - vadSpeechStartedAt);
      var avgVoiceRms = vadVoiceFrames > 0 ? (vadVoiceRmsSum / vadVoiceFrames) : 0;
      var dynThreshold = getSpeechRmsThreshold();
      if (vadTriggeredDuringAiSpeech && vadPeakRms < VAD_ECHO_PEAK_BARGE_IN_MIN) {
        return false;
      }
      return (
        vadSpeaking &&
        vadVoiceFrames >= VAD_MIN_VOICE_FRAMES &&
        vadVoicedMs >= VAD_MIN_VOICED_MS &&
        actualSpeechSpan >= VAD_MIN_SPEECH_SPAN_MS &&
        vadPeakRms >= Math.max(VAD_PEAK_RMS_MIN, dynThreshold * 1.25) &&
        avgVoiceRms >= dynThreshold
      );
    }

    function updateVadStats(rms, nowMs, frameDtMs) {
      var isContinuous = (typeof listenMode !== "undefined" && listenMode === "continuous");
      var echoGated = (isContinuous && isEchoGatingActive(nowMs));
      var dynThreshold = getSpeechRmsThreshold();
      var requiredOnset = echoGated ? VAD_ECHO_ONSET_MIN_FRAMES : VAD_ONSET_MIN_FRAMES;
      vadSampleCount++;
      if (rms > vadPeakRms) vadPeakRms = rms;
      if (rms >= dynThreshold) {
        vadOnsetFrames++;
        vadVoiceFrames++;
        vadVoicedMs += frameDtMs;
        vadVoiceRmsSum += rms;
        if (!vadSpeaking) {
          if (vadOnsetFrames === 1) {
            vadCandidateStartedAt = nowMs;
          }
          if (vadOnsetFrames >= requiredOnset) {
            vadSpeaking = true;
            vadSpeechStartedAt = vadCandidateStartedAt || nowMs;
            continuousLastActivityAt = nowMs;
            if (echoGated) {
              vadTriggeredDuringAiSpeech = true;
            }
            // 人开口确认起音且 AI 正在播音时，触发瞬时 barge-in 静音
            var aiSpeaking = (typeof isAiSpeakingNow === "function") ? isAiSpeakingNow() : false;
            if (aiSpeaking && (!echoGated || rms >= VAD_ECHO_PEAK_BARGE_IN_MIN)) {
              if (typeof triggerLocalBargeIn === "function") {
                triggerLocalBargeIn("continuous_voice_barge_in");
              }
            }
          }
        }
        vadLastVoiceAt = nowMs;
      } else {
        vadOnsetFrames = 0;
        if (!vadSpeaking && !echoGated && rms < VAD_SPEECH_RMS_MIN) {
          noiseFloorRms = Math.max(0.003, Math.min(0.020, noiseFloorRms * 0.95 + rms * 0.05));
        }
      }
    }

    function cleanRecognizedSpeechText(rawText) {
      var s = String(rawText || "").trim();
      if (!s) return "";
      if (/^\s*(?:[\[(（【][^\]）】]{1,36}[\])）】]\s*)+$/.test(s)) return "";
      if (/^[\s.…,，。！？!?、;；:：\-—~～·'"“”‘’()（）\[\]【】♪🎵_]+$/.test(s)) return "";
      s = s.replace(
        /([\u4e00-\u9fff])[\s,，.。!！?？;；:：…\-—]*(?:thank\s+you(?:\s+very\s+much|\s+so\s+much|\s+for\s+watching|\s+for\s+listening)?|thanks(?:\s+a\s+lot|\s+for\s+watching|\s+for\s+listening)?|please\s+subscribe|like\s+and\s+subscribe|see\s+you\s+next\s+time|(?:[\.…]{2,}))[\s,，.。!！?？;；:：…]*$/i,
        "$1"
      ).trim();
      if (!s) return "";
      var lower = s.toLowerCase();
      if (
        lower.indexOf("请不吝点赞") >= 0 ||
        lower.indexOf("明镜与点点") >= 0 ||
        lower.indexOf("优优独播剧场") >= 0 ||
        lower.indexOf("subtitles by ") >= 0 ||
        lower.indexOf("amara.org") >= 0
      ) {
        return "";
      }
      var parts = lower.split(/[.!?。！？,，;；:：…~～—\n]+/);
      var hasClause = false;
      for (var i = 0; i < parts.length; i++) {
        var clause = parts[i].replace(/\s+/g, " ").replace(/^[\s'"\-_]+|[\s'"\-_]+$/g, "");
        if (!clause) continue;
        hasClause = true;
        if (!WHISPER_HALLUCINATION_SET[clause]) {
          return s;
        }
      }
      return hasClause ? "" : "";
    }

    // 花瓣动画状态（6 片花瓣围绕内部偏心锚点保持等比形态，以平滑相位呼吸 + 轻柔音量包络律动）
    // 三档自适应语音能力（默认零密钥 Tier 0，挂载后由 /api/workbench/desktop-voice/capabilities 更新）
    var voiceCapabilities = {
      active_tier: "tier0_local_or_browser",
      stt_backend: "browser_speech",
      tier1_profile_configured: false,
      browser_speech_fallback: true
    };
    var browserRecognition = null;
    var browserRecognitionActive = false;
    var useBrowserSttPrimary = false;
    var liveInterimText = "";

    function getSpeechRecognitionCtor() {
      return window.SpeechRecognition || window.webkitSpeechRecognition || null;
    }

    function reportVoiceChannelState(overrideState) {
      var channelState = overrideState || (
        listenMode === "ptt"
          ? "listening_ptt"
          : (listenMode === "continuous"
              ? (isAiSpeakingNow() ? "ducked" : "listening_continuous")
              : (isAiSpeakingNow() ? "speaking" : (state.narrationMode === "silent" ? "silent" : (state.narratorMuted ? "muted" : "idle"))))
      );
      send({ t: "human.voice.state", state: channelState });
      notifyParentState({
        voiceListenMode: listenMode,
        voiceChannelState: channelState,
        voiceTranscribing: transcribingCount > 0,
        voiceSpeaking: isAiSpeakingNow(),
        voiceTier: voiceCapabilities.active_tier,
        voiceSttBackend: useBrowserSttPrimary ? "browser_speech" : voiceCapabilities.stt_backend
      });
    }

    function triggerLocalBargeIn(reason) {
      var wasSpeaking = isAiSpeakingNow();
      stopSpeech();
      send({ t: "human.barge_in", reason: reason || "human.barge_in" });
      if (wasSpeaking) {
        notifyParentState({ voiceNotice: "正在听您说" });
      }
      reportVoiceChannelState();
    }

    function triggerEmergencyStop(reason) {
      var stopReason = reason || "desktop_emergency_stop";
      stopSpeech();
      clearDesktopExecuting();
      send({ t: "human.abort", reason: stopReason, stop_speech: true });
      notifyParentState({ voiceNotice: "正在停止…" });
      fetch("/api/workbench/desktop-voice/interrupt", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          session_id: sid || null,
          reason: stopReason,
          abort_batch: true,
          stop_speech: true,
          interrupt_session: true
        })
      }).then(function (r) {
        return r.json().catch(function () { return {}; });
      }).then(function () {
        showToast("已停止当前操作", { ms: 2200 });
        notifyParentState({ voiceNotice: "已停止" });
      }).catch(function () {
        showToast("已停止", { ms: 2000 });
        notifyParentState({ voiceNotice: "已停止" });
      });
    }

    function fetchVoiceCapabilities() {
      fetch("/api/workbench/desktop-voice/capabilities")
        .then(function (r) { return r.ok ? r.json() : null; })
        .then(function (cap) {
          if (!cap || typeof cap !== "object") return;
          voiceCapabilities = cap;
          useBrowserSttPrimary = (cap.stt_backend === "browser_speech" && !!getSpeechRecognitionCtor());
          notifyParentState({
            voiceCapabilities: cap,
            voiceTier: cap.active_tier || "tier0_local_or_browser",
            voiceSttBackend: useBrowserSttPrimary ? "browser_speech" : (cap.stt_backend || "browser_speech")
          });
        })
        .catch(function () {});
    }
    fetchVoiceCapabilities();
    var rotorAngle = 0;
    var smoothRms = 0;
    var petalAnimStates = [];
    for (var pi = 0; pi < petalNodes.length; pi++) {
      petalAnimStates.push({
        baseAngle: pi * 60,
        curScale: 1
      });
    }

    function setPetalListenState(stateAttr) {
      var st = stateAttr || (transcribingCount > 0 && listenMode === "idle" ? "transcribing" : listenMode);
      if (petalListener) {
        petalListener.setAttribute("data-listen-state", st);
        petalListener.setAttribute("aria-pressed", st !== "idle" ? "true" : "false");
      }
      if (petalDockRow) petalDockRow.setAttribute("data-listen-state", st);
      reportVoiceChannelState();
    }

    function showTranscribedText(recognizedText, isFinal) {
      var clean = String(recognizedText || "").trim();
      if (!clean) return;
      if (isFinal !== false) {
        showToast(clean, { ms: 4200, voice: true });
      }
      notifyParentState({
        voiceTranscript: clean,
        voiceFinal: isFinal !== false
      });
    }

    function dispatchRecognizedTextDirectly(recognizedText) {
      var clean = cleanRecognizedSpeechText(recognizedText);
      if (!clean) return;
      transcribingCount++;
      setPetalListenState(listenMode);
      fetch("/api/workbench/desktop-voice/dispatch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          text: clean,
          session_id: sid || null,
          agent: state.selectedAgent || null,
          intent_mode: "auto",
          check_echo: true
        })
      }).then(function (r) {
        return r.json().catch(function () { return {}; }).then(function (body) {
          if (!r.ok) throw new Error(body.detail || ("HTTP " + r.status));
          return body;
        });
      }).then(function (res) {
        if (res && res.status === "echo_filtered") {
          return;
        }
        if (res && res.agent) state.selectedAgent = res.agent;
        if (res && res.session_id) {
          applyBoundSession(res.session_id, { agent: (res && res.agent) || state.selectedAgent });
        } else if (res && res.handle) {
          pollPendingHandle(res.handle, (res && res.agent) || state.selectedAgent);
        }
        userSentThisLoad = true;
        skillSent = true;
        hasRestoredSession = true;
        setSessionActive(true);
        if (res && res.status !== "aborted") {
          markDesktopExecuting(10000);
        } else {
          clearDesktopExecuting();
        }
        syncSessionRecords();
        showTranscribedText(clean, true);
      }).catch(function (err) {
        showToast((err && err.message) ? err.message : "发送语音指令失败，请稍后重试", { bad: true });
      }).then(function () {
        transcribingCount = Math.max(0, transcribingCount - 1);
        setPetalListenState(listenMode);
      });
    }

    function stopBrowserSpeechRecognition() {
      browserRecognitionActive = false;
      liveInterimText = "";
      if (browserRecognition) {
        try { browserRecognition.onend = null; browserRecognition.stop(); } catch (e) {}
        browserRecognition = null;
      }
    }

    function startBrowserSpeechRecognition(mode, dispatchFinal) {
      var Ctor = getSpeechRecognitionCtor();
      if (!Ctor) return false;
      stopBrowserSpeechRecognition();
      try {
        var rec = new Ctor();
        rec.continuous = (mode === "continuous");
        rec.interimResults = true;
        rec.lang = (navigator.language && navigator.language.toLowerCase().indexOf("en") === 0) ? "en-US" : "zh-CN";
        rec.onresult = function (ev) {
          var interim = "";
          var finalText = "";
          for (var i = ev.resultIndex; i < ev.results.length; i++) {
            var seg = ev.results[i];
            var chunk = seg && seg[0] ? String(seg[0].transcript || "") : "";
            if (seg.isFinal) finalText += chunk;
            else interim += chunk;
          }
          if (interim.trim()) {
            liveInterimText = interim.trim();
            continuousLastActivityAt = Date.now();
            // 浏览器流式预览实时推送至顶部字幕气泡
            showTranscribedText(liveInterimText, false);
            if (isAiSpeakingNow() && !isEchoGatingActive(Date.now())) {
              triggerLocalBargeIn("browser_stt_barge_in");
            }
          }
          if (finalText.trim()) {
            var finalClean = cleanRecognizedSpeechText(finalText.trim());
            liveInterimText = "";
            continuousLastActivityAt = Date.now();
            if (finalClean && dispatchFinal) {
              dispatchRecognizedTextDirectly(finalClean);
            }
          }
        };
        rec.onerror = function (ev) {
          var code = ev && ev.error ? String(ev.error) : "";
          if (code === "network" && dispatchFinal) {
            showToast("当前无法使用语音识别，请检查网络或稍后再试", { bad: true });
          }
        };
        rec.onend = function () {
          if (browserRecognitionActive && listenMode === "continuous") {
            try { rec.start(); } catch (e) {}
          }
        };
        browserRecognition = rec;
        browserRecognitionActive = true;
        rec.start();
        return true;
      } catch (e) {
        browserRecognition = null;
        browserRecognitionActive = false;
        return false;
      }
    }

    function sampleAudioLevel() {
      if (!analyser || !audioData) {
        currentRms = 0;
        return 0;
      }
      try {
        analyser.getByteTimeDomainData(audioData);
        var sumSq = 0;
        for (var i = 0; i < audioData.length; i++) {
          var v = (audioData[i] - 128) / 128;
          sumSq += v * v;
        }
        currentRms = Math.sqrt(sumSq / audioData.length);
      } catch (e) {
        currentRms = 0;
      }
      return currentRms;
    }

    function tickPetals(now) {
      if (petalRotor && petalNodes.length && shouldAnimateStage()) {
        var rms = (listenMode === "ptt" || listenMode === "continuous") ? sampleAudioLevel() : 0;
        var active = (listenMode === "ptt" || listenMode === "continuous");
        smoothRms += ((active ? rms : 0) - smoothRms) * 0.14;
        var speed = active
          ? (0.34 + Math.min(0.48, smoothRms * 2.8))
          : (transcribingCount > 0 ? 0.42 : 0.12);
        rotorAngle = (rotorAngle + speed) % 360;
        petalRotor.style.transform = "rotate(" + rotorAngle.toFixed(2) + "deg)";

        var voiceLift = Math.min(0.095, smoothRms * 0.85);
        for (var i = 0; i < petalNodes.length; i++) {
          var st = petalAnimStates[i];
          var phase = i * (Math.PI / 3);
          var targetScale;
          if (active) {
            var wave = Math.sin(now * 0.0034 + phase);
            targetScale = 1 + wave * (0.032 + voiceLift * 0.35) + voiceLift * 0.55;
            st.curScale += (targetScale - st.curScale) * 0.09;
          } else {
            var amp = transcribingCount > 0 ? 0.028 : 0.018;
            targetScale = 1 + amp * Math.sin(now * 0.0021 + phase);
            st.curScale += (targetScale - st.curScale) * 0.08;
          }
          var s = st.curScale.toFixed(3);
          petalNodes[i].style.transform =
            "rotate(" + st.baseAngle + "deg) scale(" + s + ", " + s + ")";
        }

        // 持续监听超时自动休眠（默认 120s 无有效说话，自动退回待命释放麦克风）
        if (listenMode === "continuous") {
          var idleNowMs = Date.now();
          if (continuousLastActivityAt > 0 && (idleNowMs - continuousLastActivityAt) >= VAD_CONTINUOUS_IDLE_SLEEP_MS) {
            listenMode = "idle";
            stopBrowserSpeechRecognition();
            discardNextStop = true;
            releaseMicStream();
            setPetalListenState("idle");
            showToast("长时间未说话，已暂停聆听", { ms: 2600 });
            notifyParentState({ voiceNotice: "已暂停聆听" });
          }
        }

        // 持续监听与 PTT 模式下的语音活动检测 (VAD) 与能量预检
        if (active && mediaRecorder && mediaRecorder.state === "recording") {
          var nowMs = Date.now();
          var frameDtMs = lastVadSampleAt > 0 ? Math.min(100, Math.max(8, nowMs - lastVadSampleAt)) : 16;
          lastVadSampleAt = nowMs;
          updateVadStats(rms, nowMs, frameDtMs);

          if (listenMode === "continuous") {
            if (vadSpeaking) {
              var silenceDuration = nowMs - vadLastVoiceAt;
              var totalElapsedSinceOnset = nowMs - vadSpeechStartedAt;
              if (silenceDuration >= VAD_SILENCE_HOLD_MS || totalElapsedSinceOnset >= VAD_MAX_SPEECH_MS) {
                flushContinuousSegment(hasValidSpeechSegment());
              }
            } else if (nowMs - vadSegmentStartedAt >= VAD_IDLE_ROLL_MS) {
              // 纯静音或微弱底噪段定期滚动清空，避免长静音被拼进下一句或触发 Whisper 幻觉
              flushContinuousSegment(false);
            }
          }
        } else {
          lastVadSampleAt = 0;
        }
      }
      requestAnimationFrame(tickPetals);
    }
    requestAnimationFrame(tickPetals);

    function pickSupportedMimeType() {
      if (typeof MediaRecorder === "undefined" || !MediaRecorder.isTypeSupported) return "";
      var types = [
        "audio/webm;codecs=opus",
        "audio/webm",
        "audio/ogg;codecs=opus",
        "audio/mp4"
      ];
      for (var i = 0; i < types.length; i++) {
        if (MediaRecorder.isTypeSupported(types[i])) return types[i];
      }
      return "";
    }

    function ensureMicStream() {
      if (mediaStream && mediaStream.active) {
        return Promise.resolve(mediaStream);
      }
      if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
        var hint = (window.isSecureContext === false)
          ? "当前网页无法开启麦克风，请通过本机地址或安全链接打开"
          : "当前浏览器暂不支持麦克风录音";
        showToast(hint, { bad: true });
        return Promise.reject(new Error(hint));
      }
      return navigator.mediaDevices.getUserMedia({
        audio: {
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true
        }
      }).then(function (stream) {
        mediaStream = stream;
        try {
          var Ctx = window.AudioContext || window.webkitAudioContext;
          if (Ctx) {
            if (!audioCtx) audioCtx = new Ctx();
            if (audioCtx.state === "suspended") audioCtx.resume();
            var source = audioCtx.createMediaStreamSource(stream);
            analyser = audioCtx.createAnalyser();
            analyser.fftSize = 256;
            source.connect(analyser);
            audioData = new Uint8Array(analyser.frequencyBinCount);
          }
        } catch (e) {}
        return stream;
      });
    }

    function releaseMicStream() {
      if (mediaRecorder && mediaRecorder.state !== "inactive") {
        try { mediaRecorder.stop(); } catch (e) {}
      }
      mediaRecorder = null;
      if (mediaStream) {
        try {
          mediaStream.getTracks().forEach(function (t) { t.stop(); });
        } catch (e) {}
        mediaStream = null;
      }
      currentRms = 0;
    }

    function uploadAudioBlob(blob) {
      if (!blob || blob.size < MIN_AUDIO_BLOB_BYTES) {
        if (listenMode === "idle") {
          setPetalListenState("idle");
        }
        return;
      }
      transcribingCount++;
      if (listenMode === "idle") {
        setPetalListenState("transcribing");
      } else if (listenMode === "continuous") {
        setPetalListenState("continuous");
      }

      var reader = new FileReader();
      reader.onloadend = function () {
        var dataUrl = typeof reader.result === "string" ? reader.result : "";
        fetch("/api/workbench/desktop-voice/transcribe", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            audio_base64: dataUrl,
            mime_type: blob.type || "audio/webm",
            filename: "speech.webm",
            session_id: sid || null,
            agent: state.selectedAgent || null,
            auto_send: true,
            intent_mode: "auto"
          })
        }).then(function (r) {
          return r.json().catch(function () { return {}; }).then(function (body) {
            if (!r.ok) throw new Error(body.detail || ("HTTP " + r.status));
            return body;
          });
        }).then(function (res) {
          if (res && res.fallback_to_browser_stt) {
            // 零密钥且无本地离线二进制时，静默切至浏览器原生流式听写，绝不弹出工程配置黑话
            useBrowserSttPrimary = !!getSpeechRecognitionCtor();
            if (useBrowserSttPrimary && listenMode === "continuous") {
              startBrowserSpeechRecognition("continuous", true);
            }
            if (!useBrowserSttPrimary) {
              showToast("当前浏览器暂不支持直接语音识别，请在设置中配置语音服务后重试", { bad: true });
            }
            return;
          }
          if (res && res.reason === "echo_filtered") {
            return;
          }
          var recognized = (res && res.text) ? cleanRecognizedSpeechText(res.text) : "";
          if (res && res.agent) {
            state.selectedAgent = res.agent;
          }
          if (res && res.session_id) {
            applyBoundSession(res.session_id, { agent: (res && res.agent) || state.selectedAgent });
          } else if (res && res.handle) {
            pollPendingHandle(res.handle, (res && res.agent) || state.selectedAgent);
          }
          if (recognized) {
            userSentThisLoad = true;
            skillSent = true;
            hasRestoredSession = true;
            setSessionActive(true);
            if (res && res.status !== "aborted") {
              markDesktopExecuting(10000);
            } else {
              clearDesktopExecuting();
            }
            syncSessionRecords();
            showTranscribedText(recognized, true);
          }
          setPetalListenState(listenMode);
        }).catch(function (err) {
          var rawMsg = (err && err.message) ? String(err.message).trim() : "";
          showToast(rawMsg || "语音识别暂时不可用，请稍后重试", { bad: true });
          setPetalListenState(listenMode);
        }).then(function () {
          transcribingCount = Math.max(0, transcribingCount - 1);
          setPetalListenState(listenMode);
        });
      };
      reader.readAsDataURL(blob);
    }

    function spawnRecorder(stream) {
      var nowMs = Date.now();
      recordedChunks = [];
      discardNextStop = false;
      resetVadSegmentStats(nowMs);
      var mime = pickSupportedMimeType();
      var rec = mime ? new MediaRecorder(stream, { mimeType: mime }) : new MediaRecorder(stream);
      rec._startedAt = nowMs;
      rec._listenMode = listenMode;
      rec.ondataavailable = function (ev) {
        if (ev.data && ev.data.size > 0) recordedChunks.push(ev.data);
      };
      rec.onstop = function () {
        var shouldDiscard = discardNextStop;
        var chunks = recordedChunks.slice();
        recordedChunks = [];
        var segDurationMs = Math.max(0, Date.now() - (rec._startedAt || vadSegmentStartedAt));
        var segMode = rec._listenMode || "continuous";
        var isSpeechValid = hasValidSpeechSegment();
        if (segMode === "continuous" && !isSpeechValid) {
          shouldDiscard = true;
        } else if (segMode === "ptt") {
          if (segDurationMs < PTT_MIN_DURATION_MS) {
            shouldDiscard = true;
          } else if (vadSampleCount >= 4 && (vadVoiceFrames < 2 || vadPeakRms < VAD_SPEECH_RMS_MIN)) {
            shouldDiscard = true;
          }
        }
        if (!shouldDiscard && !useBrowserSttPrimary && chunks.length > 0) {
          var blob = new Blob(chunks, { type: rec.mimeType || "audio/webm" });
          uploadAudioBlob(blob);
        }
        if (listenMode === "continuous" && mediaStream && mediaStream.active) {
          try {
            mediaRecorder = spawnRecorder(mediaStream);
            mediaRecorder.start(150);
          } catch (e) {}
        }
      };
      return rec;
    }

    function flushContinuousSegment(shouldUpload) {
      if (!mediaRecorder || mediaRecorder.state !== "recording") return;
      discardNextStop = !shouldUpload;
      try {
        mediaRecorder.stop();
      } catch (e) {}
    }

    function startPttListening() {
      if (listenMode === "continuous") return;
      if (listenMode === "ptt") return;
      // 按下麦键毫秒级触发 barge-in 静音当前 AI 播报
      triggerLocalBargeIn("ptt_barge_in");
      listenMode = "ptt";
      setPetalListenState("ptt");
      if (useBrowserSttPrimary) {
        startBrowserSpeechRecognition("ptt", true);
      } else if (getSpeechRecognitionCtor()) {
        // 辅助实时字幕预览（不重复派发，最终以服务端转写为准）
        startBrowserSpeechRecognition("ptt", false);
      }
      ensureMicStream().then(function (stream) {
        if (listenMode !== "ptt") {
          releaseMicStream();
          return;
        }
        mediaRecorder = spawnRecorder(stream);
        mediaRecorder.start(120);
      }).catch(function () {
        stopBrowserSpeechRecognition();
        listenMode = "idle";
        setPetalListenState("idle");
      });
    }

    function stopPttListening() {
      if (listenMode !== "ptt") return;
      listenMode = "idle";
      if (!useBrowserSttPrimary) {
        stopBrowserSpeechRecognition();
      } else if (browserRecognition) {
        try { browserRecognition.stop(); } catch (e) {}
        browserRecognitionActive = false;
      }
      if (mediaRecorder && mediaRecorder.state === "recording") {
        discardNextStop = useBrowserSttPrimary;
        try { mediaRecorder.stop(); } catch (e) {}
      }
      setPetalListenState(transcribingCount > 0 ? "transcribing" : "idle");
      setTimeout(function () {
        if (listenMode === "idle") releaseMicStream();
      }, 180);
    }

    function stopAllListening() {
      if (listenMode === "idle") return;
      listenMode = "idle";
      stopBrowserSpeechRecognition();
      discardNextStop = true;
      releaseMicStream();
      setPetalListenState("idle");
    }

    function toggleContinuousListening() {
      if (listenMode === "continuous") {
        listenMode = "idle";
        stopBrowserSpeechRecognition();
        discardNextStop = !hasValidSpeechSegment() || useBrowserSttPrimary;
        releaseMicStream();
        setPetalListenState("idle");
        return;
      }
      listenMode = "continuous";
      continuousLastActivityAt = Date.now();
      setPetalListenState("continuous");
      if (useBrowserSttPrimary) {
        startBrowserSpeechRecognition("continuous", true);
      } else if (getSpeechRecognitionCtor()) {
        startBrowserSpeechRecognition("continuous", false);
      }
      ensureMicStream().then(function (stream) {
        if (listenMode !== "continuous") {
          releaseMicStream();
          return;
        }
        mediaRecorder = spawnRecorder(stream);
        mediaRecorder.start(150);
      }).catch(function () {
        stopBrowserSpeechRecognition();
        listenMode = "idle";
        setPetalListenState("idle");
      });
    }

    function handleAltRightDown() {
      if (altRightHeld) return;
      altRightHeld = true;
      startPttListening();
    }

    function handleAltRightUp() {
      if (!altRightHeld) return;
      altRightHeld = false;
      stopPttListening();
    }

    function handleCtrlRightDown() {
      var now = Date.now();
      if (now - lastCtrlRightDownAt <= 380) {
        lastCtrlRightDownAt = 0;
        toggleContinuousListening();
      } else {
        lastCtrlRightDownAt = now;
      }
    }

    function handleEscapeDoublePress() {
      var now = Date.now();
      if (now - lastEscDownAt <= 600) {
        lastEscDownAt = 0;
        triggerEmergencyStop("double_esc_emergency_stop");
      } else {
        lastEscDownAt = now;
      }
    }

    window.addEventListener("keydown", function (e) {
      if (e.code === "AltRight") {
        e.preventDefault();
        if (!e.repeat) handleAltRightDown();
      } else if (e.code === "ControlRight") {
        if (!e.repeat) handleCtrlRightDown();
      } else if (e.code === "Escape" && !e.repeat) {
        handleEscapeDoublePress();
      }
    }, true);

    window.addEventListener("keyup", function (e) {
      if (e.code === "AltRight") {
        e.preventDefault();
        handleAltRightUp();
      }
    }, true);

    window.addEventListener("blur", function () {
      if (altRightHeld) {
        altRightHeld = false;
        stopPttListening();
      }
    });

    window.addEventListener("message", function (e) {
      var d = e && e.data;
      if (!d || d.type !== "frago:desktop-hotkey") return;
      if (d.action === "alt-right-down") handleAltRightDown();
      else if (d.action === "alt-right-up") handleAltRightUp();
      else if (d.action === "ctrl-right-down") handleCtrlRightDown();
      else if (d.action === "esc-double") triggerEmergencyStop("parent_double_esc_emergency_stop");
    });

    window.addEventListener("message", function (e) {
      var d = e && e.data;
      if (!d || d.type !== "frago:desktop-voice-cmd") return;
      if (d.action === "toggle-continuous") toggleContinuousListening();
      else if (d.action === "ptt-start") startPttListening();
      else if (d.action === "ptt-stop") stopPttListening();
      else if (d.action === "stop-listening") stopAllListening();
      else if (d.action === "barge-in") triggerLocalBargeIn("toolbar_barge_in");
      else if (d.action === "emergency-stop") triggerEmergencyStop("toolbar_emergency_stop");
    });

    els.applyContinuousListeningPref = function (enabled) {
      var want = !!enabled;
      var prev = state.continuousListeningPref;
      state.continuousListeningPref = want;
      if (ROLE === "camera" || !inputAllowed) return;
      if (want && prev === false && listenMode === "idle" && isStageVisible()) {
        toggleContinuousListening();
      } else if (!want && listenMode === "continuous") {
        stopAllListening();
      }
    };

    var petalHoldTimer = null;
    var petalPttTriggered = false;
    var petalSkipNextClick = false;
    if (petalListener) {
      petalListener.addEventListener("pointerdown", function (e) {
        if (!inputAllowed || e.button !== 0) return;
        e.preventDefault();
        e.stopPropagation();
        petalPttTriggered = false;
        if (petalHoldTimer) {
          clearTimeout(petalHoldTimer);
          petalHoldTimer = null;
        }
        petalHoldTimer = setTimeout(function () {
          petalHoldTimer = null;
          petalPttTriggered = true;
          petalSkipNextClick = true;
          startPttListening();
        }, 220);
      });
      var finishPetalPointer = function (isCancel) {
        if (petalHoldTimer) {
          clearTimeout(petalHoldTimer);
          petalHoldTimer = null;
        }
        if (petalPttTriggered) {
          petalPttTriggered = false;
          stopPttListening();
          return;
        }
        if (isCancel) return;
      };
      petalListener.addEventListener("pointerup", function () { finishPetalPointer(false); });
      petalListener.addEventListener("pointercancel", function () { finishPetalPointer(true); });
      petalListener.addEventListener("pointerleave", function () {
        if (petalPttTriggered || petalHoldTimer) finishPetalPointer(true);
      });
      petalListener.addEventListener("click", function (e) {
        e.preventDefault();
        e.stopPropagation();
        if (!inputAllowed) return;
        if (petalSkipNextClick) {
          petalSkipNextClick = false;
          return;
        }
        if (listenMode !== "idle") {
          stopAllListening();
        } else {
          toggleContinuousListening();
        }
      });
      petalListener.addEventListener("keydown", function (e) {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          e.stopPropagation();
          if (!inputAllowed) return;
          if (listenMode !== "idle") {
            stopAllListening();
          } else {
            toggleContinuousListening();
          }
        }
      });
    }
  }

  /* ── 桌布：噪声网格渐变 ──────────────────────────────────
     窗口只占桌面中间，四周原先是一整片死渐变，录进视频里像贴纸压在纯色板上。

     这里的做法照抄 stripe.com 首页那块渐变（kevinhufnagl 的还原实现）。
     它和"自己画几条色带再模糊"是两条完全不同的路，差别有三处，每一处都
     直接决定成品是高级还是廉价：

     1. **不画任何形状。** 铺一张平面，平面上每个点的颜色由三维单纯形噪声
        (simplex noise) 决定，没有一条边界是人定的。手画的正弦曲线无论怎么
        模糊，看着都像人工吹出来的烟——因为它本来就是。
     2. **混色权重取噪声的四次方。** 半透明色带互相叠加在数学上必然趋向灰
        （青绿叠琥珀出橄榄褐是必然，不是没调好）。四次方让只有噪声很强的
        地方才上色，于是大片区域保持接近纯色，只留很窄的过渡带。
     3. **颜色同色系、明度相近。** 四个颜色是一组，不是各挑各的。

     噪声的第三维走时间：整块色场是在"长"而不是在"移动"，所以看不出运动
     方向，只觉得它活着。顺带它每帧都真的重画一次——CDP 只在页面重绘时
     产帧，桌面静止时帧率掉到 3fps 上下，运镜就会一顿一顿。

     所有数值取自 stripe 实现的默认值，注释里标了原名，改的时候有据可依。 */

  /* 三维单纯形噪声。Stefan Gustavson / Ashima Arts 的公有领域参考实现，
     ES5 直译。不引第三方库是这套 UI 的硬约束（不外链任何 CDN）。 */
  var SNOISE = (function () {
    var G = [[1,1,0],[-1,1,0],[1,-1,0],[-1,-1,0],
             [1,0,1],[-1,0,1],[1,0,-1],[-1,0,-1],
             [0,1,1],[0,-1,1],[0,1,-1],[0,-1,-1]];
    var P = [151,160,137,91,90,15,131,13,201,95,96,53,194,233,7,225,140,36,103,30,69,
      142,8,99,37,240,21,10,23,190,6,148,247,120,234,75,0,26,197,62,94,252,219,203,117,
      35,11,32,57,177,33,88,237,149,56,87,174,20,125,136,171,168,68,175,74,165,71,134,
      139,48,27,166,77,146,158,231,83,111,229,122,60,211,133,230,220,105,92,41,55,46,
      245,40,244,102,143,54,65,25,63,161,1,216,80,73,209,76,132,187,208,89,18,169,200,
      196,135,130,116,188,159,86,164,100,109,198,173,186,3,64,52,217,226,250,124,123,5,
      202,38,147,118,126,255,82,85,212,207,206,59,227,47,16,58,17,182,189,28,42,223,183,
      170,213,119,248,152,2,44,154,163,70,221,153,101,155,167,43,172,9,129,22,39,253,19,
      98,108,110,79,113,224,232,178,185,112,104,218,246,97,228,251,34,242,193,238,210,
      144,12,191,179,162,241,81,51,145,235,249,14,239,107,49,192,214,31,181,199,106,157,
      184,84,204,176,115,121,50,45,127,4,150,254,138,236,205,93,222,114,67,29,24,72,243,
      141,128,195,78,66,215,61,156,180];
    var PP = new Uint8Array(512);
    for (var q = 0; q < 512; q++) PP[q] = P[q & 255];
    var F3 = 1 / 3, G3 = 1 / 6;
    function dot(g, x, y, z) { return g[0] * x + g[1] * y + g[2] * z; }
    return function (x, y, z) {
      var s = (x + y + z) * F3;
      var i = Math.floor(x + s), j = Math.floor(y + s), k = Math.floor(z + s);
      var t = (i + j + k) * G3;
      var x0 = x - (i - t), y0 = y - (j - t), z0 = z - (k - t);
      var i1, j1, k1, i2, j2, k2;
      if (x0 >= y0) {
        if (y0 >= z0)      { i1=1;j1=0;k1=0; i2=1;j2=1;k2=0; }
        else if (x0 >= z0) { i1=1;j1=0;k1=0; i2=1;j2=0;k2=1; }
        else               { i1=0;j1=0;k1=1; i2=1;j2=0;k2=1; }
      } else {
        if (y0 < z0)       { i1=0;j1=0;k1=1; i2=0;j2=1;k2=1; }
        else if (x0 < z0)  { i1=0;j1=1;k1=0; i2=0;j2=1;k2=1; }
        else               { i1=0;j1=1;k1=0; i2=1;j2=1;k2=0; }
      }
      var x1 = x0 - i1 + G3,      y1 = y0 - j1 + G3,      z1 = z0 - k1 + G3;
      var x2 = x0 - i2 + 2 * G3,  y2 = y0 - j2 + 2 * G3,  z2 = z0 - k2 + 2 * G3;
      var x3 = x0 - 1 + 3 * G3,   y3 = y0 - 1 + 3 * G3,   z3 = z0 - 1 + 3 * G3;
      var ii = i & 255, jj = j & 255, kk = k & 255;
      var n = 0, tt;
      tt = 0.6 - x0*x0 - y0*y0 - z0*z0;
      if (tt > 0) { tt *= tt; n += tt * tt * dot(G[PP[ii+PP[jj+PP[kk]]] % 12], x0, y0, z0); }
      tt = 0.6 - x1*x1 - y1*y1 - z1*z1;
      if (tt > 0) { tt *= tt; n += tt * tt * dot(G[PP[ii+i1+PP[jj+j1+PP[kk+k1]]] % 12], x1, y1, z1); }
      tt = 0.6 - x2*x2 - y2*y2 - z2*z2;
      if (tt > 0) { tt *= tt; n += tt * tt * dot(G[PP[ii+i2+PP[jj+j2+PP[kk+k2]]] % 12], x2, y2, z2); }
      tt = 0.6 - x3*x3 - y3*y3 - z3*z3;
      if (tt > 0) { tt *= tt; n += tt * tt * dot(G[PP[ii+1+PP[jj+1+PP[kk+1]]] % 12], x3, y3, z3); }
      return 32 * n;
    };
  })();

  function startWallpaper() {
    var cv = els.wpMesh;
    if (!cv) return;
    var cx = cv.getContext("2d");
    var W = cv.width, H = cv.height;
    var img = cx.createImageData(W, H);
    var buf = img.data;

    /* 配色是一组四个，不是各挑各的：base 打底，另外三个是"波层"，按噪声
       强度往底上盖。同组之内色相相邻、明度相近，混出来才不会发灰。
       换配色：地址栏加 ?wp=<名字>，不带就用 indigo。 */
    var PALETTES = {
      plum:   ["140f26", "4a2a7a", "8f2f5e", "2f5a9e"],  // 深紫 → 洋红 → 蓝（Stripe 原配色降明度）
      indigo: ["101a33", "23306b", "3a3a86", "553f8f"],  // 靛蓝 → 紫罗兰（Linear / Big Sur 深色一路）
      mono:   ["07080c", "0c0f18", "121624", "181d30"],  // 深空碳晶黑曜石微澜，克制内敛不抢前景
      forest: ["0a1a18", "123330", "164a44", "1a5e63"]   // 墨绿 → 青，和终端窗口同语系
    };
    function hex2rgb(h) {
      return [parseInt(h.slice(0, 2), 16), parseInt(h.slice(2, 4), 16), parseInt(h.slice(4, 6), 16)];
    }
    var pick = (location.search.match(/[?&]wp=([a-z]+)/) || [])[1];
    var PAL = PALETTES[pick] || PALETTES.mono;   // 2026-08-24 改默认：indigo 那档的第四色 #553f8f 在录屏里是一块抢戏的亮紫，深色内容压不住它。mono 只有明度起伏，不跟画面争。还原：app.js.bak-20260824-wp
    var BASE = hex2rgb(PAL[0]);
    // 桌面底色跟着配色走。画布不透明，这层底只在首帧之前和画布放大后
    // 四边那一两像素露出来，颜色对不上就会看见一圈接缝。
    if (cv.parentNode) cv.parentNode.style.background = "#" + PAL[0];
    var LAYERS = [
      { rgb: hex2rgb(PAL[1]) },
      { rgb: hex2rgb(PAL[2]) },
      { rgb: hex2rgb(PAL[3]) }
    ];
    // 每层的噪声参数，值来自 stripe 实现（原名标在后面）。三层频率/速度/
    // 种子都错开，色团才不会同步呼吸——同步了就一眼假。
    for (var li = 0; li < LAYERS.length; li++) {
      var e = li + 1;
      LAYERS[li].fx = 2 + e / 4;            // noiseFreq.x
      LAYERS[li].fy = 3 + e / 4;            // noiseFreq.y
      LAYERS[li].speed = 11 + 0.3 * e;      // noiseSpeed（走第三维＝时间）
      LAYERS[li].flow = 6.5 + 0.3 * e;      // noiseFlow（横向漂移）
      LAYERS[li].seed = 5 + 10 * e;         // noiseSeed
      LAYERS[li].floor = 0.1;               // noiseFloor
      LAYERS[li].ceil = 0.63 + 0.07 * e;    // noiseCeil
    }
    // 全局频率：噪声坐标 = 桌面像素 × 这两个数。整屏只跨约 1.5×2 个噪声
    // 单位，所以画面上是两三团大色块，不是一片细碎纹理——这是"大气"和
    // "廉价"的分界线。
    var FX = 14e-5, FY = 29e-5, TSCALE = 5e-6;   // freqX / freqY / u_global.noiseSpeed
    var REF_W = 1920, REF_H = 1080;

    // 顶部压暗。stripe 只压绿通道（color.g -= pow(...) * 0.4），单通道压暗
    // 会让暗处偏品红而不是单纯变黑，质感来源之一。0.4 是它 hero banner 的
    // 强度，桌面上太重，这里减到 0.16 只留一点色偏。
    var SHADOW_POWER = 6, SHADOW_AMT = 0.08, SHADOW_SKEW = Math.sin(-12);

    function smoothstep(a, b, v) {
      var u = (v - a) / (b - a);
      u = u < 0 ? 0 : u > 1 ? 1 : u;
      return u * u * (3 - 2 * u);
    }

    var t0 = null, last = 0, ms = 0;
    var rafId = null;
    var firstDrawn = false;
    function loop(ts) {
      rafId = null;
      if (firstDrawn && !shouldAnimateStage()) {
        last = 0;
        return;
      }
      if (t0 === null) { t0 = ts; last = ts; }
      else if (last === 0) { last = ts; }
      // 帧间隔钳在 1/15 秒：切后台或掉帧回来时，时间不会一次跳一大段，
      // 画面不会"闪一下"。stripe 原实现同样这么钳。
      ms += Math.min(ts - last, 1000 / 15);
      last = ts;
      var T = ms * TSCALE;

      var p = 0;
      for (var py = 0; py < H; py++) {
        var v = (py + 0.5) / H;
        var ny = (v * 2 - 1) * REF_H * FY;
        var sy = 1 - v;                     // stripe 的 st.y 从底边起算
        for (var px = 0; px < W; px++) {
          var u = (px + 0.5) / W;
          var nx = (u * 2 - 1) * REF_W * FX;
          var r = BASE[0], g = BASE[1], b = BASE[2];
          for (var i = 0; i < LAYERS.length; i++) {
            var L = LAYERS[i];
            var n = SNOISE(nx * L.fx + T * L.flow, ny * L.fy, T * L.speed + L.seed);
            n = smoothstep(L.floor, L.ceil, n / 2 + 0.5);
            var w = n * n * n * n;          // 四次方：只有强噪声处才上色
            if (w > 0.001) {
              r += (L.rgb[0] - r) * w;
              g += (L.rgb[1] - g) * w;
              b += (L.rgb[2] - b) * w;
            }
          }
          // 幂次项本身能到 11 以上（顶边 1.5 的 6 次方），不封顶就会把顶部
          // 的绿通道整个减没，剩红蓝＝一片紫——不管选什么配色都被染成紫色。
          // 先把它归一化到 0..1，再乘强度，最多只拿掉 SHADOW_AMT 那么多。
          var sh = Math.pow(sy + SHADOW_SKEW * u, SHADOW_POWER);
          g -= (sh > 1 ? 1 : sh) * SHADOW_AMT * 255;
          buf[p++] = r;
          buf[p++] = g < 0 ? 0 : g;
          buf[p++] = b;
          buf[p++] = 255;
        }
      }
      cx.putImageData(img, 0, 0);
      firstDrawn = true;
      if (shouldAnimateStage()) {
        rafId = requestAnimationFrame(loop);
      } else {
        last = 0;
      }
    }
    els.wakeWallpaper = function () {
      if (rafId !== null) return;
      if (!firstDrawn || shouldAnimateStage()) {
        rafId = requestAnimationFrame(loop);
      }
    };
    els.wakeWallpaper();
  }

  /* ── 扫描灯 ──────────────────────────────────────────────
     一个光点沿底边往复扫（KITT 那种），48 格离散灯条，拖尾 6 格。

     它首先是**取景保障**，其次才是装饰：CDP 只在页面重绘时产帧，
     桌面静止时 screencast 掉到 3fps 上下，运镜（推近/摇镜）就会一顿一顿，
     人眼盯着看很难受。canvas 逐帧重画持续触发重绘，实测把帧率钉在 90 上下。

     为什么不用 CSS transform 动画：那个走合成器层，虽然本机实测也能出帧，
     但它依赖浏览器的合成策略，换个版本或开了省电模式就可能不再触发。
     canvas 每帧真的画一次，重绘是确定的。 */
  function startScanline() {
    var c = els.scanline;
    if (!c) return;
    var x = c.getContext("2d");
    var N = 48, W = 1920 / N, GLOW = 6, SPEED = 0.10;
    var t = 0;
    var rafId = null;
    var firstDrawn = false;
    function loop() {
      rafId = null;
      if (firstDrawn && !shouldAnimateStage()) return;
      t += SPEED;
      // 往复用三角波：0 → N-1 → 0，端点自然减速，不需要额外缓动
      var p = (N - 1) * Math.abs(((t / (N - 1)) % 2) - 1);
      x.clearRect(0, 0, 1920, 18);
      for (var i = 0; i < N; i++) {
        var a = Math.max(0, 1 - Math.abs(i - p) / GLOW);
        a = a * a;                      // 衰减取平方，主光点更突出、拖尾更收敛
        if (a < 0.01) continue;
        x.globalAlpha = a;
        x.fillStyle = "#8b7cff";
        x.fillRect(i * W + 1, 14, W - 2, 2);
      }
      x.globalAlpha = 1;
      firstDrawn = true;
      if (shouldAnimateStage()) {
        rafId = requestAnimationFrame(loop);
      }
    }
    els.wakeScanline = function () {
      if (rafId !== null) return;
      if (!firstDrawn || shouldAnimateStage()) {
        rafId = requestAnimationFrame(loop);
      }
    };
    els.wakeScanline();
  }

  function handleStageVisibilityChange() {
    if (!isStageVisible()) return;
    fitStage();
    tickClock();
    if (state.wsOpen) {
      wakeStageLoops();
      sendLayout();
    } else if (state.configReady) {
      connect();
    }
    if (els.syncSessionRecords) els.syncSessionRecords();
  }

  function applyDesktopConfig(d) {
    if (!d || typeof d !== "object") return;
    if (typeof d.resolution === "string" && d.resolution.trim()) {
      var rm = d.resolution.trim().match(/(\d+)\s*[×xX]\s*(\d+)/);
      if (rm) {
        var rw = parseInt(rm[1], 10);
        var rh = parseInt(rm[2], 10);
        if (rw >= 320 && rh >= 240) {
          CONFIG.desktop = { w: rw, h: rh };
          state.customResolution = true;
          if (els.stage) els.stage.dataset.resolution = rw + "×" + rh;
          fitStage();
          if (state.wsOpen && !state.syncing) sendLayout();
        }
      }
    }
    if (d.fps !== undefined && d.fps !== null) {
      var fpsNum = parseInt(String(d.fps), 10);
      if (fpsNum > 0 && isFinite(fpsNum)) {
        state.fpsLimit = fpsNum;
        if (els.stage) els.stage.dataset.fps = String(fpsNum);
        if (state.frameThrottleTimer) {
          clearTimeout(state.frameThrottleTimer);
          state.frameThrottleTimer = null;
          drainFrame();
        }
      }
    }
    if (typeof d.narrationMode === "string") {
      state.narrationFromParent = true;
      setNarrationMode(d.narrationMode, { silentParent: true });
    } else if (typeof d.narrator === "boolean") {
      state.narrationFromParent = true;
      setNarrationMode(d.narrator ? "broadcast" : "mute_audio", { silentParent: true });
    }
    if (typeof d.continuousListening === "boolean") {
      if (typeof els.applyContinuousListeningPref === "function") {
        els.applyContinuousListeningPref(d.continuousListening);
      } else {
        state.continuousListeningPref = d.continuousListening;
      }
    }
    if ((d.mode === "takeover" || d.mode === "observe") && ROLE !== "camera") {
      var wantTakeover = d.mode === "takeover";
      if (!!state.takeover !== wantTakeover && typeof els.setTakeover === "function") {
        els.setTakeover(wantTakeover, { silentParent: true });
      }
    }
  }

  function setViewApp(nextApp, opts) {
    var allowedApps = ["all", "term", "browser", "image", "video", "slide", "overlay"];
    var target = typeof nextApp === "string" ? nextApp.trim() : "all";
    if (allowedApps.indexOf(target) < 0) target = "all";
    state.viewApp = target;
    if (els.stage) els.stage.dataset.viewApp = target;

    if (target === "term" || target === "browser" || target === "image" || target === "video") {
      if (els.slideLayer && !state.slideOn) {
        els.slideLayer.removeAttribute("data-preview-empty");
        els.slideLayer.classList.remove("in");
        els.slideLayer.hidden = true;
      }
      if (els.overlayLayer) els.overlayLayer.removeAttribute("data-preview-active");
      if (!state.open[target]) openWin(target, 0);
      if (state.minimized[target]) restoreWin(target);
      applyFocus(target);
      if (state.wsOpen) send({ t: "human.focus", win: target, on: true });
    } else if (target === "slide") {
      if (els.overlayLayer) els.overlayLayer.removeAttribute("data-preview-active");
      if (els.slideLayer) {
        if (!state.slideOn) {
          els.slideLayer.setAttribute("data-preview-empty", "true");
        } else {
          els.slideLayer.removeAttribute("data-preview-empty");
        }
        els.slideLayer.hidden = false;
        void els.slideLayer.offsetWidth;
        els.slideLayer.classList.add("in");
      }
      if (els.mbApp) els.mbApp.textContent = "Slide";
    } else if (target === "overlay") {
      if (els.slideLayer && !state.slideOn) {
        els.slideLayer.removeAttribute("data-preview-empty");
        els.slideLayer.classList.remove("in");
        els.slideLayer.hidden = true;
      }
      if (els.overlayLayer) {
        els.overlayLayer.setAttribute("data-preview-active", overlays.length ? "false" : "true");
      }
      if (els.mbApp) els.mbApp.textContent = "Overlay";
    } else {
      if (els.slideLayer) {
        els.slideLayer.removeAttribute("data-preview-empty");
        if (!state.slideOn) {
          els.slideLayer.classList.remove("in");
          els.slideLayer.hidden = true;
        }
      }
      if (els.overlayLayer) els.overlayLayer.removeAttribute("data-preview-active");
      if (els.mbApp) {
        els.mbApp.textContent = state.focus ? (state.appNames[state.focus] || state.focus) : "Finder";
      }
    }

    if (opts && opts.notifyParent) {
      notifyParentState({ app: target });
    }
  }

  function setupDockSwitcher() {
    if (ROLE === "camera") return;
    WINS.forEach(function (w) {
      var d = dockEl(w);
      if (!d) return;
      d.addEventListener("click", function (e) {
        e.preventDefault();
        e.stopPropagation();
        if (!state.open[w]) openWin(w, 0);
        if (state.minimized[w]) restoreWin(w);
        applyFocus(w);
        if (state.wsOpen) send({ t: "human.focus", win: w, on: true });
        if (state.viewApp && state.viewApp !== "all") {
          setViewApp(w, { notifyParent: true });
        } else {
          notifyParentState({ app: w });
        }
      });
    });
  }

  function boot() {
    els.stage = $("stage");
    els.clock = $("mb-clock");
    els.mbApp = $("mb-app");
    els.winTerm = $("win-term");
    els.winBrowser = $("win-browser");
    els.winImage = $("win-image");
    els.winVideo = $("win-video");
    els.videoView = $("video-view");
    els.slideLayer = $("slide-layer");
    els.slideFrame = $("slide-frame");
    els.strapLayer = $("strap-layer");
    els.termScroll = $("term-scroll");
    els.termScreen = $("term-screen");
    els.imageView = $("image-view");
    els.imageTitle = $("image-title");
    els.canvas = $("browser-canvas");
    els.ctx = els.canvas.getContext("2d");
    els.dock = $("dock");
    els.dockTerm = $("dock-term");
    els.dockBrowser = $("dock-browser");
    els.dockImage = $("dock-image");
    els.dockVideo = $("dock-video");
    els.caption = $("caption");
    els.narrationBadge = $("stage-narration-badge");
    els.narrationBadgeText = $("stage-narration-badge-text");
    els.captionModeMeta = $("stage-caption-mode-meta");
    els.captionTag = $("stage-caption-tag");
    els.captionHint = $("stage-caption-hint");
    els.captionSilentBar = $("stage-caption-silent-bar");
    els.restoreBroadcast = $("stage-restore-broadcast");
    els.overlayLayer = $("overlay-layer");
    els.vcursor = $("vcursor");
    els.rippleLayer = $("ripple-layer");
    els.scanline = $("scanline");
    els.wpMesh = $("wp-mesh");
    els.addrUrl = $("addr-url");
    els.addr = els.winBrowser.querySelector(".addressbar");
    els.menubar = $("menubar");
    els.tabStrip = $("tab-strip");
    els.tabTitle = $("tab-title");
    els.browserTitle = $("browser-title");
    els.spinner = $("addr-spinner");
    els.newtab = $("browser-newtab");

    if (els.stage) {
      els.stage.dataset.resolution = CONFIG.desktop.w + "×" + CONFIG.desktop.h;
      els.stage.dataset.fps = String(state.fpsLimit);
      els.stage.dataset.narrator = state.narratorMuted ? "muted" : "on";
      els.stage.dataset.narration = state.narrationMode;
      els.stage.dataset.viewApp = state.viewApp;
      els.stage.dataset.soundUnlocked = state.soundUnlocked ? "true" : "false";
    }
    setNarrationMode(state.narrationMode, { silentParent: true });
    if (els.restoreBroadcast && ROLE !== "camera") {
      els.restoreBroadcast.addEventListener("click", function (e) {
        e.preventDefault();
        e.stopPropagation();
        setNarrationMode("broadcast");
        fetch("/api/workbench/desktop-voice/narration-mode", {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ narration_mode: "broadcast" })
        }).catch(function () {});
      });
    }

    fitStage();
    measureHeaders();
    tickClock();
    setInterval(tickClock, 1000);
    window.addEventListener("resize", function () {
      fitStage();
      handleStageVisibilityChange();
    });
    document.addEventListener("visibilitychange", handleStageVisibilityChange);
    window.addEventListener("message", function (e) {
      var d = e && e.data;
      if (!d || typeof d !== "object") return;
      if (d.type === "frago:desktop-visibility") {
        state.hostVisible = !!d.visible;
        handleStageVisibilityChange();
      } else if (d.type === "frago:desktop-config") {
        applyDesktopConfig(d);
      } else if (d.type === "frago:desktop-unlock-audio") {
        unlockAudio();
      } else if (d.type === "frago:desktop-app") {
        setViewApp(d.app, { notifyParent: false });
      } else if (d.type === "frago:desktop-agent") {
        if (els.switchDesktopAgent) els.switchDesktopAgent(d.agent);
      }
    });
    setupHumanInput();
    els.soundUnlock = setupSoundUnlock();
    setupBrowserTakeover();
    setupDockSwitcher();
    blockInput();

    startWallpaper();
    startScanline();
    WINS.forEach(function (w) { applyGeom(w, state.geom[w], 0); });
    // 播放状态每变一次就重报一次 layout。不挂这些的话，broker 只知道自己
    // 发过什么指令，不知道片子有没有真的开播——而"发过 play"与"在播"
    // 在画面停住时长得一模一样。timeupdate 不挂：它一秒四次，会把 layout 淹掉。
    ["loadedmetadata", "play", "pause", "seeked", "ended", "error"]
      .forEach(function (evt) {
        els.videoView.addEventListener(evt, function () { sendLayout(); });
      });
    // dock 的灯照初始开关状态点亮。broker 一连上就会补发四个程序各自的真实
    // 状态覆盖这里，这只是连上之前的样子。
    WINS.forEach(function (w) {
      dockEl(w).classList.toggle("running", state.open[w]);
      winEl(w).hidden = !state.open[w];
    });
    applyFocus("term");
    moveCursor(CONFIG.desktop.w / 2, CONFIG.desktop.h / 2, 0);

    fetch("config.json")
      .then(function (r) { return r.json(); })
      .then(function (cfg) {
        if (cfg.brokerWs) CONFIG.brokerWs = cfg.brokerWs;
        if (cfg.uiVersion) CONFIG.uiVersion = cfg.uiVersion;
        if (cfg.contentId) CONFIG.contentId = cfg.contentId;
        if (cfg.instanceId) CONFIG.instanceId = cfg.instanceId;
        if (cfg.desktop) { CONFIG.desktop = cfg.desktop; fitStage(); }
        if (typeof cfg.resolution === "string" && !state.customResolution) {
          applyDesktopConfig({ resolution: cfg.resolution });
        }
        if (typeof cfg.fps === "number" && cfg.fps > 0) {
          applyDesktopConfig({ fps: cfg.fps });
        }
        if (typeof cfg.continuousListening === "boolean") {
          state.continuousListeningPref = cfg.continuousListening;
        }
        if (!state.narrationFromParent && typeof cfg.narrationMode === "string") {
          setNarrationMode(cfg.narrationMode, { silentParent: true });
        }
      })
      .catch(function () { /* 无 config.json 时用默认值 */ })
      .then(function () {
        CONFIG.brokerWs = resolveBrokerWs(CONFIG.brokerWs);
        state.configReady = true;
        connect();
      });
  }

  document.addEventListener("DOMContentLoaded", boot);
})();
