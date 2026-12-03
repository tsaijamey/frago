// frago bridge — New-session Agent kernel resolution aligned 1:1 with WebUI
// (`src/frago/client/src/hooks/useAgentClients.ts`).
//
// Priority (P1 > P2 > P3):
//   P1. Explicit one-shot manual override in the current new-session attempt
//   P2. Selected employee's pinned kernel (`kernel_mode === "pinned"`)
//   P3. Server-configured global default main Agent (`main_default.agent_kernel` -> `default` -> first selectable)
//
// Legacy `settings.lastAgent` stored in chrome.storage.local MUST NOT override
// the server default; temporary switches apply to one session only.

(function (root, factory) {
    const api = factory();
    if (typeof module === "object" && module && module.exports) {
        module.exports = api;
    }
    if (root) {
        root.FragoAgentResolution = api;
    }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
    "use strict";

    function isAgentSelectable(ag) {
        if (!ag || typeof ag !== "object") return false;
        if (typeof ag.selectable === "boolean") return ag.selectable;
        if (typeof ag.available === "boolean") return ag.available;
        return Boolean(ag.installed);
    }

    function employeeFollowsMain(employee) {
        if (!employee || typeof employee !== "object") return true;
        const own = String(employee.agent_kernel || employee.default_agent || "").trim();
        return employee.kernel_mode !== "pinned" || !own;
    }

    function resolveEmployeeKernel(employee, mainDefault, fallbackDefault) {
        if (employee && employee.kernel_mode === "pinned") {
            const pinned = String(employee.agent_kernel || employee.default_agent || "").trim();
            if (pinned) return pinned;
        }
        const mainKernel = String(mainDefault?.agent_kernel || "").trim();
        if (mainKernel) return mainKernel;
        return String(fallbackDefault || "").trim();
    }

    function pickDefaultAgent(agents, fallbackDefault, mainDefault) {
        const list = Array.isArray(agents) ? agents : [];
        const selectable = list.filter(isAgentSelectable);
        const configured = String(mainDefault?.agent_kernel || "").trim();
        if (configured && selectable.some((a) => a.agent_type === configured)) {
            return configured;
        }
        if (selectable.length === 0) return "";
        const fallback = String(fallbackDefault || "").trim();
        if (fallback && selectable.some((a) => a.agent_type === fallback)) {
            return fallback;
        }
        return String(selectable[0].agent_type || "");
    }

    function resolveDefaultForSlot({ employee, agents, mainDefault, fallbackDefault }) {
        const list = Array.isArray(agents) ? agents : [];
        const selectable = list.filter(isAgentSelectable);
        if (employee) {
            const own = resolveEmployeeKernel(employee, mainDefault, fallbackDefault);
            if (own && selectable.some((a) => a.agent_type === own)) {
                return own;
            }
        }
        return pickDefaultAgent(list, fallbackDefault, mainDefault);
    }

    function resolveNewSessionAgent({ manualAgent, employee, agents, mainDefault, fallbackDefault }) {
        const list = Array.isArray(agents) ? agents : [];
        const selectable = list.filter(isAgentSelectable);
        const manual = String(manualAgent || "").trim();
        if (manual && selectable.some((a) => a.agent_type === manual)) {
            return manual;
        }
        return resolveDefaultForSlot({ employee, agents: list, mainDefault, fallbackDefault });
    }

    return {
        isAgentSelectable,
        employeeFollowsMain,
        resolveEmployeeKernel,
        pickDefaultAgent,
        resolveDefaultForSlot,
        resolveNewSessionAgent,
    };
});
