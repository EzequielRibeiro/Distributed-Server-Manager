# Customer-to-Agent latency (#1194)

Status: implementation in PR #1195. Controlled Horizon and VPS homologation is pending.

## Existing behavior

The customer instance workspace displays `telemetry.latency_ms`, which for DayZ and Minecraft Java is a local Agent-to-game query on loopback. The placement selector uses a geographic estimate, not a network probe. Historical samples retain their original meaning. See #173 and #569.

## Contract

| Metric | Source | Presentation |
| --- | --- | --- |
| Client-to-Agent | Direct HTTPS request from the browser to an explicitly configured public probe on the selected Agent host | Measured HTTPS response time, session-local, timestamped |
| Agent-to-game | Existing runtime telemetry | Internal game response; legacy `latency_ms` unchanged |
| Geographic | Existing geographic model | Estimated, never measured |
| Unavailable | No probe, failure, or insufficient valid samples | Unavailable; no implicit substitution with local or Controller latency |

The Controller resolves only an authorized instance or eligible public placement reference to an administrator-configured probe URL. Existing tenant and runtime eligibility rules remain authoritative. Do not use client-supplied latency for authorization. A public probe hostname is inherently visible to the browser; it must not expose internal hostnames, IDs, secrets or administrative API endpoints. Reconcile this with #173. Never route the measurement through the Controller or a CDN that terminates the measurement elsewhere.

The probe is opt-in, minimal, HTTPS-only and independent of the management API. No arbitrary destinations, credentials, redirects, or private address discovery. Validate configuration, restrict CORS to configured panel origins, bound request rate and work, return no sensitive data, use no-store. CORS is not authentication or rate limiting. Do not automatically modify production firewall/TLS or service permissions. Prefer existing primitives and platform parity for Linux, Windows, standalone and Hybrid.

The browser uses a monotonic clock, bounded requests (five samples, timeout, cancellation, bounded concurrency), a short session-local cache keyed by destination, and a documented minimum success threshold and median. Discard stale results when instance/runtime changes. Explicitly distinguish measured, estimated and unavailable values and disclose that HTTPS response time includes protocol/server overhead and is not native game ping. No shared historical storage for personal measurements. Geographic fallback remains explicitly estimated; never reinterpret legacy history. Placement ranking must preserve eligibility and capacity and handle missing measurements transparently.

## Implementation and acceptance

- [x] Inspect current main and repository instructions; design the smallest compatible Controller/Agent contract and secure endpoint, with mixed-version fallback.
- [x] Add direct browser measurement, separate labels and history, and eligible placement recommendation; avoid additional dependencies where possible.
- [x] Add deterministic tests for distinct Agents, timing, timeout, cancellation, stale selection, missing data, endpoint and tenant isolation, TLS/CORS/rate limits, platform parity and legacy compatibility.
- [x] Run the focused suites locally, including security, placement and telemetry regressions. See the verification record below for baseline failures and the outstanding native run.
- [ ] Controlled real-browser validation against Horizon and VPS, preserving game PID/starttime/InvocationID; no production changes or restarts without explicit authorization.

Keep PR in Draft pending review and validation. No release/tag/publication, no changes to active `/opt/dsm` or VPS, no expansion into DayZ shutdown or file management (#1192). Respect #1096 release HOLD.


## Configuração opt-in

Adicione `client_latency_probe` ao `agent.json` do Agent. O Linux standalone usa normalmente `/etc/capivara-agent/agent.json`, o Windows usa `%ProgramData%/CapivaraAgent/agent.json` e o Hybrid usa `runtime/hybrid-agent-state/agent.json` na instalação do Controller. As entradas abaixo são ilustrativas.

```json
{
  "client_latency_probe": {
    "bind": "0.0.0.0",
    "port": 8443,
    "public_url": "https://probe-a.example.net:8443/.well-known/capivara-latency-v1",
    "panel_origins": ["https://painel.example.net"],
    "cert_file": "/path/to/probe-fullchain.pem",
    "key_file": "/path/to/probe-key.pem"
  }
}
```

Configure o hostname dedicado com DNS público que aponte diretamente para o host do Agent. Confirme os registros A e AAAA e a cadeia do certificado a partir da rede do cliente. Use uma porta exclusiva e indique-a na URL e na origem quando for diferente de 443. Configure o bind explicitamente com um endereço IP local. Use caminhos que a conta do serviço já possa ler. O listener exige TLS 1.2 ou superior e inicia com o processo do Agent ou do worker Hybrid. O opt-in depende da configuração explícita do operador para DNS, certificado, roteamento e firewall.

No ambiente do Controller, defina `CAPIVARA_CLIENT_LATENCY_PROBES` como um objeto JSON que mapeia cada ID interno de Agent à sua URL pública dedicada. Para Hybrid, forneça a mesma variável no ambiente do `dsm-dashboard-worker.service`. A descoberta exige URL idêntica na configuração e no anúncio recente do Agent ativo. O Controller retorna somente a URL aprovada no workspace autorizado ou junto à referência opcional de um servidor elegível, após validar contrato, runtime e disponibilidade. A janela de validade do anúncio é de 120 segundos. Os cabeçalhos CSP das páginas do cliente permitem conexões HTTPS ao caminho fixo do probe.

O probe responde com HTTP 204, corpo vazio, `Cache-Control: no-store` e um cabeçalho fixo de identificação do protocolo. A origem e a autoridade precisam coincidir com a configuração. A admissão tem limite global de 32 conexões por segundo com rajada de 64, e por IP de 2 por segundo com rajada de 16. O listener admite até 16 conexões simultâneas e encerra cada conexão em até 3 segundos, incluindo a negociação TLS.

O navegador tenta cinco requisições por destino com timeout individual de 1,5 segundo. A mediana exige três respostas válidas. O cache em memória dura 60 segundos por destino e inclui indisponibilidade. O placement acompanha até três destinos simultâneos e até 12 por seleção. Havendo medições válidas, a recomendação considera o menor tempo medido entre os Agents elegíveis com amostras suficientes. Os demais exibem a estimativa geográfica quando disponível. Sem medições, a recomendação existente continua via placement e a interface identifica a origem geográfica dos tempos. A seleção manual do usuário é preservada. O workspace e o histórico mantêm `latency_ms` como resposta interna do jogo.

## Verificação da implementação

- `python -m unittest tests/customer_client_latency_test.py tests/customer_geographic_placement_test.py tests/geographic_placement_latency_p6_test.py` — 22 testes passaram.
- `node tests/customer_client_latency_frontend_test.js`, `node tests/customer_placement_client_frontend_test.js`, `node tests/customer_placement_selector_frontend_test.js` e `node tests/customer_agent_location_options_frontend_test.js` — passaram.
- As suítes locais de workspace, placement, TLS do Controller, heartbeat autenticado, isolamento de assets, telemetria do Minecraft, histórico e paridade Linux, Windows e Hybrid passaram quando executadas em processos separados. Em `instance_runtime_telemetry_test.py`, a falha de medição do diretório de armazenamento também ocorre na revisão inicial `0fde355f`.
- `pytest -q tests/test_customer_team_isolation.py tests/test_area_role_isolation.py tests/test_customer_rbac_policy.py tests/test_customer_security.py tests/test_customer_api_surfaces.py` — 15 passaram. As quatro falhas também ocorrem em `0fde355f`. Três fixtures usam referências anteriores a `CLI-NNNNNN` e uma espera a chamada de autenticação sem o parâmetro `area`.
- Os empacotadores Linux e Windows incluíram localmente os módulos compartilhados. O pacote Linux também incluiu os módulos no caminho de compatibilidade para updaters antigos.
- Chromium headless confirmou duas medições HTTPS diretas contra dois listeners isolados, com portas e hostnames distintos, TLS com certificado de teste, CORS real e a CSP do painel. Esse ensaio foi feito em loopback, com DNS simulado no navegador.

A homologação ainda precisa registrar o destino e as amostras de Horizon e VPS a partir de um navegador real, com a identidade de cada jogo confirmada por PID, starttime e InvocationID antes e depois. Mantenha a PR em Draft durante essa etapa e respeite o HOLD #1096.
