(() => {
  const invoke = window.__TAURI__?.core?.invoke;
  const isZh = (navigator.language || "zh").toLowerCase().startsWith("zh");

  const I18N = {
    zh: {
      subtitle: "正在准备本地常驻运行环境…",
      ready: "后台服务已就绪，正在进入驾驶舱…",
      failed: "当前网络不通，无法下载所需组件或服务启动受阻。请检查网络连接后稍后重试。",
      step_uv: "准备运行时管理器（uv）",
      step_frago: "安装 Python 3.13 与 Frago 核心（frago-core）",
      step_server: "启动独立后台服务并进入驾驶舱",
      doctor_title: "环境体检结果",
      doctor_ok: "当前环境健康，无阻塞项。",
      toggle_logs: "查看详细日志",
      btn_retry: "重试",
      btn_doctor: "环境体检",
      btn_logs: "打开日志目录",
      btn_enter: "进入驾驶舱",
      checking: "正在检查…",
      running: "正在执行…",
    },
    en: {
      subtitle: "Preparing your local Frago background runtime…",
      ready: "Background server is ready. Opening cockpit…",
      failed: "Unable to reach the network to download required components. Please check your internet connection and try again.",
      step_uv: "Prepare runtime manager (uv)",
      step_frago: "Install Python 3.13 & Frago core (frago-core)",
      step_server: "Start detached background server & open cockpit",
      doctor_title: "Environment Diagnostics",
      doctor_ok: "Environment looks healthy with no blocking issues.",
      toggle_logs: "View details",
      btn_retry: "Retry",
      btn_doctor: "Diagnostics",
      btn_logs: "Open Logs",
      btn_enter: "Open Cockpit",
      checking: "Checking…",
      running: "Running…",
    },
  };

  const t = (key) => (isZh ? I18N.zh[key] : I18N.en[key]) || key;

  document.querySelectorAll("[data-i18n]").forEach((el) => {
    el.textContent = t(el.getAttribute("data-i18n"));
  });

  const subtitle = document.getElementById("subtitle");
  const logOutput = document.getElementById("log-output");
  const doctorCard = document.getElementById("doctor-card");
  const doctorBadge = document.getElementById("doctor-badge");
  const doctorIssues = document.getElementById("doctor-issues");
  const btnRetry = document.getElementById("btn-retry");
  const btnDoctor = document.getElementById("btn-doctor");
  const btnLogs = document.getElementById("btn-logs");
  const btnEnter = document.getElementById("btn-enter");

  let discoveredUrl = null;

  function appendLogs(lines) {
    if (!lines || !lines.length) return;
    logOutput.textContent += lines.join("\n") + "\n";
    logOutput.scrollTop = logOutput.scrollHeight;
  }

  function setStep(name, state, desc) {
    const li = document.querySelector(`.step[data-step="${name}"]`);
    const descEl = document.getElementById(`desc-${name}`);
    if (li) {
      li.classList.remove("running", "done", "error");
      if (state) li.classList.add(state);
    }
    if (descEl && desc) descEl.textContent = desc;
  }

  async function showDoctor() {
    if (!invoke) return;
    doctorCard.classList.remove("hidden");
    doctorBadge.textContent = "checking";
    doctorIssues.innerHTML = "";
    try {
      const report = await invoke("run_doctor");
      doctorBadge.textContent = report.overall_status || "unknown";
      const issues = Array.isArray(report.issues) ? report.issues : [];
      if (!issues.length) {
        const okDiv = document.createElement("div");
        okDiv.className = "issue info";
        okDiv.textContent = t("doctor_ok");
        doctorIssues.appendChild(okDiv);
      } else {
        issues.forEach((item) => {
          const box = document.createElement("div");
          box.className = `issue ${item.severity || "info"}`;
          const summary = document.createElement("div");
          summary.textContent = item.summary || item.code;
          const fix = document.createElement("div");
          fix.className = "issue-fix";
          fix.textContent = item.remediation || "";
          box.appendChild(summary);
          box.appendChild(fix);
          doctorIssues.appendChild(box);
        });
      }
    } catch (err) {
      doctorBadge.textContent = "error";
      doctorIssues.textContent = String(err);
    }
  }

  async function runBootstrapFlow() {
    if (!invoke) {
      subtitle.textContent = "Tauri runtime bridge unavailable (preview mode).";
      return;
    }

    btnRetry.classList.add("hidden");
    subtitle.textContent = t("subtitle");

    const state = await invoke("get_bootstrap_state");
    if (state.server_running && state.server_url) {
      discoveredUrl = state.server_url;
      setStep("uv", "done", state.uv_path || "ok");
      setStep("frago", "done", state.frago_path || "ok");
      setStep("server", "done", state.server_url);
      subtitle.textContent = t("ready");
      window.location.replace(state.server_url);
      return;
    }

    for (const step of ["uv", "frago", "server"]) {
      setStep(step, "running", t("running"));
      const outcome = await invoke("run_bootstrap_step", { step });
      appendLogs(outcome.logs);
      if (!outcome.ok) {
        setStep(step, "error", outcome.message);
        subtitle.textContent = t("failed");
        btnRetry.classList.remove("hidden");
        document.getElementById("log-box").open = true;
        await showDoctor();
        return;
      }
      setStep(step, "done", outcome.message);
      if (outcome.server_url) {
        discoveredUrl = outcome.server_url;
      }
    }

    if (!discoveredUrl) {
      discoveredUrl = await invoke("discover_server");
    }
    if (discoveredUrl) {
      subtitle.textContent = t("ready");
      btnEnter.classList.remove("hidden");
      window.location.replace(discoveredUrl);
    } else {
      subtitle.textContent = t("failed");
      btnRetry.classList.remove("hidden");
      await showDoctor();
    }
  }

  btnRetry.addEventListener("click", () => runBootstrapFlow());
  btnDoctor.addEventListener("click", () => showDoctor());
  btnLogs.addEventListener("click", () => invoke && invoke("open_logs_dir"));
  btnEnter.addEventListener("click", () => {
    if (discoveredUrl) window.location.replace(discoveredUrl);
  });

  const params = new URLSearchParams(window.location.search);
  if (params.get("view") === "doctor") {
    subtitle.textContent = t("doctor_title");
    showDoctor();
    if (invoke) {
      invoke("discover_server").then((url) => {
        if (url) {
          discoveredUrl = url;
          btnEnter.classList.remove("hidden");
        }
      });
    }
  } else {
    runBootstrapFlow();
  }
})();
