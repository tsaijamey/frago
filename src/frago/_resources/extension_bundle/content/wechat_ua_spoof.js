// frago bridge — WeChat built-in browser UA alignment (MAIN world, document_start)
//
// Keeps JS-visible navigator.userAgent / navigator.appVersion aligned with the
// declarativeNetRequest header rule (`rules/wechat_ua.json`) on WeChat article
// and front-end H5 pages ONLY. Admin console paths such as /cgi-bin/* are
// strictly excluded.
//
// Deliberately does NOT stub window.WeixinJSBridge: faking an empty bridge can
// make WeChat page scripts call unsupported native APIs or stall rendering.
(() => {
    "use strict";

    const WECHAT_UA =
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 " +
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36 NetType/WIFI " +
        "MicroMessenger/7.0.20.1781(0x6700143B) MacWechat/3.8.9(0x13080910) " +
        "UnifiedPCMacWechat(0xf264011d) XWEB/14197";
    const WECHAT_APP_VERSION = WECHAT_UA.replace(/^Mozilla\//, "");

    const WECHAT_ARTICLE_PATH_RE =
        /^\/(?:s(?:\/|$)|mp\/(?:appmsg|wappoc_appmsgcaptcha|homepage|profile_ext|rumor|show_refutation|getappmsgext|appmsg_comment|videoplayer|newappmsgvote|readtemplate|appmsg_weapp|appmsg_like|reward|relatedarticle|wapcommreport|underline)(?:\/|$))/i;

    if (
        typeof location !== "object" ||
        location.hostname !== "mp.weixin.qq.com" ||
        !WECHAT_ARTICLE_PATH_RE.test(location.pathname)
    ) {
        return;
    }

    const MARK = "__fragoWechatUaApplied";
    if (globalThis[MARK]) {
        return;
    }

    const proto = typeof Navigator === "function" ? Navigator.prototype : null;
    if (!proto) {
        return;
    }

    try {
        Object.defineProperty(proto, "userAgent", {
            get: () => WECHAT_UA,
            configurable: true,
        });
        Object.defineProperty(proto, "appVersion", {
            get: () => WECHAT_APP_VERSION,
            configurable: true,
        });
        Object.defineProperty(globalThis, MARK, {
            value: true,
            configurable: true,
            enumerable: false,
            writable: false,
        });
    } catch (_) {
        // Never break page execution if navigator properties are non-configurable.
    }
})();
