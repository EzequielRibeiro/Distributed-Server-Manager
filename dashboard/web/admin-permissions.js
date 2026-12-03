(() => {
  const status = document.getElementById("permission-status");
  const agents = document.getElementById("permission-agents");
  const exportButton = document.getElementById("permission-export");
  const labels = {
    consistent: "metadados consistentes", divergent: "divergências",
    unknown: "desconhecido", stale: "desatualizado",
  };
  let current;
  const request = (path) => fetch(path, {headers: {"X-Capivara-Auth-Area": "controller"}, credentials: "same-origin", cache: "no-store"});
  const text = (tag, value) => {
    const node = document.createElement(tag);
    node.textContent = value;
    return node;
  };

  function render(data) {
    const t = data.totals;
    status.textContent = `${t.agents} Agents · ${t.consistent || 0} consistentes · ${t.divergent || 0} com divergências · ${(t.unknown || 0) + (t.stale || 0)} desconhecidos ou desatualizados · ${data.critical} problemas críticos`;
    agents.replaceChildren();
    for (const agent of data.agents) {
      const detail = document.createElement("details");
      detail.append(text("summary", `${agent.name || agent.id} · ${labels[agent.status]}`));
      if (agent.report) {
        const report = agent.report;
        detail.append(text("p", `Política v${report.policy_version} · ${report.scope} · ${new Date(report.observed_at).toLocaleString("pt-BR")}`));
        const list = document.createElement("ul");
        for (const finding of report.findings) {
          list.append(text("li", `${finding.priority} · ${finding.resource} · ${finding.code} · observado ${JSON.stringify(finding.observed)} · esperado ${JSON.stringify(finding.expected)} · ${finding.occurrences || 1} observações`));
        }
        detail.append(list);
      }
      agents.append(detail);
    }
  }

  async function refresh() {
    try {
      const response = await request("/api/admin/permissions");
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      current = await response.json();
      render(current);
      exportButton.disabled = false;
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
  refresh();
})();
