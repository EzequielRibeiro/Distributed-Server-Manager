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
          const coverage = {unknown: "não validado", metadata_observed: "metadados da raiz observados", divergent: "divergência de metadados"};
          for (const item of report.resources) {
            resources.append(text("li", `${item.resource} · ${coverage[item.status]} · observado ${JSON.stringify(item.observed)} · esperado ${JSON.stringify(item.expected)}`));
          }
          detail.append(resources);
        }
      }
      if (canAudit && agent.report && agent.status !== "unknown") {
        const button = text("button", "Solicitar auditoria");
        button.type = "button";
        button.disabled = agent.audit_history.some((item) => item.status === "queued");
        button.addEventListener("click", async () => {
          button.disabled = true;
          try {
            const response = await fetch("/api/admin/permissions/audit", {
              method: "POST", credentials: "same-origin",
              headers: {"Content-Type": "application/json", "X-Capivara-Auth-Area": "controller"},
              body: JSON.stringify({agent_id: agent.id, request_id: crypto.randomUUID()}),
            });
            if (!response.ok) throw new Error(`HTTP ${response.status}`);
            await refresh();
          } catch (error) {
            status.textContent = `Auditoria indisponível (${error.message}).`;
            button.disabled = false;
          }
        });
        detail.append(button);
      }
      if (agent.audit_history.length) {
        const history = document.createElement("ul");
        const states = {queued: "na fila", completed: "concluída", expired: "expirada"};
        for (const item of agent.audit_history) {
          const result = item.result ? ` · ${labels[item.result]}` : "";
          history.append(text("li", `${new Date(item.requested_at).toLocaleString("pt-BR")} · ${item.actor} · ${states[item.status]}${result}`));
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
