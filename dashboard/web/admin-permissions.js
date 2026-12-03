(() => {
  const status = document.getElementById("permission-status");
  const agents = document.getElementById("permission-agents");
  const exportButton = document.getElementById("permission-export");
  const labels = {
    consistent: "locks consistentes", divergent: "divergências",
    unknown: "desconhecido", stale: "desatualizado",
  };
  let current;
  let canAudit = false;
  let refreshTimer;
  const expanded = new Set();
  const request = (path) => fetch(path, {headers: {"X-Capivara-Auth-Area": "controller"}, credentials: "same-origin", cache: "no-store"});
  const text = (tag, value) => {
    const node = document.createElement(tag);
    node.textContent = value;
    return node;
  };

  function commandButton(agent, label, action, payload, disabled, selection) {
    const button = text("button", label);
    button.type = "button";
    button.disabled = disabled;
    button.addEventListener("click", async () => {
      const options = selection ? selection() : payload;
      if (options?.resources?.length === 0) {
        status.textContent = "Selecione pelo menos um lock.";
        return;
      }
      button.disabled = true;
      try {
        const response = await fetch(`/api/admin/permissions/${action}`, {
          method: "POST", credentials: "same-origin",
          headers: {"Content-Type": "application/json", "X-Capivara-Auth-Area": "controller"},
          body: JSON.stringify({agent_id: agent.id, request_id: crypto.randomUUID(), ...options}),
        });
        const result = await response.json();
        if (!response.ok) throw new Error(result.message || `HTTP ${response.status}`);
        await refresh();
      } catch (error) {
        status.textContent = `Comando indisponível (${error.message}).`;
        button.disabled = false;
      }
    });
    return button;
  }

  function render(data) {
    const t = data.totals;
    status.textContent = `${t.agents} Agents · ${t.consistent || 0} com locks consistentes · ${t.divergent || 0} com divergências · ${(t.unknown || 0) + (t.stale || 0)} desconhecidos ou desatualizados · ${data.critical} problemas críticos`;
    agents.replaceChildren();
    for (const agent of data.agents) {
      const detail = document.createElement("details");
      detail.open = expanded.has(agent.id);
      detail.addEventListener("toggle", () => detail.open ? expanded.add(agent.id) : expanded.delete(agent.id));
      detail.append(text("summary", `${agent.name || agent.id} · ${labels[agent.status]}`));
      if (agent.report) {
        const report = agent.report;
        detail.append(text("p", `Política v${report.policy_version} · ${report.scope} · ${new Date(report.observed_at).toLocaleString("pt-BR")}`));
        const list = document.createElement("ul");
        for (const finding of report.findings) {
          list.append(text("li", `${finding.priority} · ${finding.resource} · ${finding.code} · observado ${JSON.stringify(finding.observed)} · esperado ${JSON.stringify(finding.expected)} · ${finding.occurrences || 1} observações`));
        }
        detail.append(list);
        if (report.resources?.length) {
          const resources = document.createElement("ul");
          const coverage = {unknown: "não validado", metadata_observed: "metadados da raiz observados", access_verified: "acesso à raiz verificado pelo Agent", divergent: "divergência de metadados"};
          for (const item of report.resources) {
            resources.append(text("li", `${item.resource} · ${coverage[item.status]} · observado ${JSON.stringify(item.observed)} · esperado ${JSON.stringify(item.expected)}`));
          }
          detail.append(resources);
        }
      }
      if (canAudit && agent.report && agent.status !== "unknown") {
        const pending = agent.audit_history.some((item) => item.status === "queued");
        detail.append(commandButton(agent, "Solicitar auditoria", "audit", {}, pending));
        const report = agent.report;
        if (report.command_version === 1 && report.complete && report.scope.endsWith(":legacy-backup-create-locks")) {
          const candidates = report.findings.filter(({code, resource, observed, expected}) =>
            code === "backup_lock_identity_mismatch" && resource.startsWith("backup-create-locks/") &&
            ["0400", "0640"].includes(observed.mode) && observed.uid === expected.uid && observed.gid === expected.gid
          ).slice(0, 16);
          if (candidates.length) {
            const resources = document.createElement("fieldset");
            resources.append(text("legend", "Locks para simular"));
            for (const item of candidates) {
              const checkbox = document.createElement("input");
              checkbox.type = "checkbox";
              checkbox.value = item.resource;
              const label = text("label", item.resource);
              label.prepend(checkbox);
              resources.append(label, document.createElement("br"));
            }
            resources.append(commandButton(agent, "Simular correção", "preview", {}, pending, () => ({
              resources: [...resources.querySelectorAll("input:checked")].map((item) => item.value),
            })));
            detail.append(resources);
          }
        }
      }
      if (agent.audit_history.length) {
        const history = document.createElement("ul");
        const states = {queued: "na fila", completed: "concluída", expired: "expirada"};
        for (const item of agent.audit_history) {
          const result = item.result ? ` · ${labels[item.result]}` : "";
          const actions = {audit: "auditoria", preview: "simulação", apply: "correção"};
          const entry = text("li", `${new Date(item.requested_at).toLocaleString("pt-BR")} · ${item.actor} · ${actions[item.action || "audit"]} · ${states[item.status]}${result}`);
          const outcomes = {eligible: "elegível", blocked: "bloqueado", validated: "validado"};
          const eligible = (item.results || []).filter((row) => row.status === "eligible").map((row) => row.resource);
          for (const row of item.results || []) {
            entry.append(text("div", `${row.resource} · ${outcomes[row.status]}${row.previous ? ` · ${row.previous.mode} → ${row.expected_mode}` : ""}`));
          }
          const pending = agent.audit_history.some((row) => row.status === "queued");
          const used = new Set(agent.audit_history.filter((row) => row.preview_id === item.id).flatMap((row) => row.resources));
          const available = eligible.filter((name) => !used.has(name));
          if (canAudit && new Date(item.expires_at) > new Date()) {
            for (const name of available) {
              entry.append(commandButton(agent, `Corrigir ${name}`, "apply", {preview_id: item.id, resources: [name]}, pending));
            }
            if (available.length > 1) {
              entry.append(commandButton(agent, "Corrigir lote da simulação", "apply", {preview_id: item.id, resources: available}, pending));
            }
          }
          history.append(entry);
        }
        detail.append(history);
      }
      agents.append(detail);
    }
  }

  async function refresh() {
    clearTimeout(refreshTimer);
    try {
      const response = await request("/api/admin/permissions");
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      current = await response.json();
      render(current);
      exportButton.disabled = false;
      if (current.agents.some((agent) => agent.audit_history.some((item) => item.status === "queued"))) {
        refreshTimer = setTimeout(refresh, 10000);
      }
    } catch (error) {
      status.textContent = `Relatórios indisponíveis (${error.message}).`;
      current = null;
      agents.replaceChildren();
      exportButton.disabled = true;
    }
  }

  document.getElementById("permission-refresh").addEventListener("click", refresh);
  exportButton.addEventListener("click", () => {
    if (!current) return;
    const url = URL.createObjectURL(new Blob([JSON.stringify(current, null, 2)], {type: "application/json"}));
    const link = document.createElement("a");
    link.href = url;
    link.download = "capivara-permissoes.json";
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  });
  request("/components/sidebar-v3.html").then(async (response) => {
    if (response.ok) document.getElementById("sidebar-component").innerHTML = await response.text();
  }).catch(() => {});
  request("/api/whoami").then((response) => response.ok ? response.json() : {}).then((user) => {
    canAudit = String(user.role || "").toLowerCase() === "admin";
  }).catch(() => {}).finally(refresh);
})();
