(function () {
  "use strict";

  const nativeFetch = window.fetch.bind(window);
  const PLACEMENT_TIMEOUT_MS = 8000;
  const CATALOG_TIMEOUT_MS = 10000;
  let coordinatesPromise = null;
  let placementStatusState = "idle";

  function setPlacementStatus(state, text) {
    placementStatusState = state;
    const node = document.getElementById("runtime-placement-status");
    if (!node) return;
    node.dataset.state = state;
    const target = node.querySelector("strong") || node;
    target.textContent = text;
  }

  function clientError(message, code, status) {
    const error = new Error(message);
    error.code = code;
    error.status = status;
    return error;
  }

  function requestCoordinates() {
    if (coordinatesPromise) return coordinatesPromise;
    if (!navigator.geolocation) {
      coordinatesPromise = Promise.resolve(null);
      return coordinatesPromise;
    }

    coordinatesPromise = new Promise(resolve => {
      navigator.geolocation.getCurrentPosition(
        position => resolve({
          latitude: position.coords.latitude,
          longitude: position.coords.longitude,
        }),
        () => resolve(null),
        {maximumAge: 300000, timeout: 5000, enableHighAccuracy: false}
      );
    });

    return coordinatesPromise;
  }

  function countryFlag(countryCode) {
    const code = String(countryCode || "").trim().toUpperCase();
    if (!/^[A-Z]{2}$/.test(code)) return "";
    return [...code].map(letter => String.fromCodePoint(127397 + letter.charCodeAt(0))).join("");
  }

  function localizedCountryName(countryCode) {
    const code = String(countryCode || "").trim().toUpperCase();
    if (!code) return "";
    try {
      return new Intl.DisplayNames(["pt-BR"], {type: "region"}).of(code) || code;
    } catch (_error) {
      return code;
    }
  }

  function recommendationLabel(item) {
    if (item.recommended === true) return "★ Servidor recomendado";
    if (item.recommendation === "higher_latency") return "Latência maior";
    if (item.recommendation === "unavailable") return "Indisponível";
    return "Boa opção";
  }

  function locationLabel(item) {
    const latency = item.latency?.value_ms ?? item.latency_ms;
    const country = String(item.country_name || "").trim() || localizedCountryName(item.country_code);
    const flag = countryFlag(item.country_code);
    const countryText = [flag, country].filter(Boolean).join(" ");
    const stateCode = String(item.state_code || "").trim().toUpperCase();
    const stateName = String(item.state_name || "").trim();
    const stateText = stateName || stateCode;
    const geographyText = [countryText, stateText].filter(Boolean).join(" - ");
    const latencyText = Number.isFinite(latency)
      ? `Estimativa geográfica ~${Math.round(Number(latency))} ms`
      : "Latência indisponível";
    return [geographyText, latencyText, recommendationLabel(item)]
      .filter(Boolean)
      .join(" · ");
  }

  function publicRegion(item) {
    const latency = item.latency?.value_ms;
    return {
      id: item.region_id,
      name: item.name || item.region_id || "Região",
      country_code: item.country_code || "",
      country_name: item.country_name || "",
      state_code: item.state_code || "",
      state_name: item.state_name || "",
      city: item.city || "",
      availability: item.availability,
      servers: Array.isArray(item.servers) ? item.servers
        .filter(server => server && /^srv-[a-f0-9]{24}$/.test(String(server.ref || "")))
        .map(server => ({
          ref: String(server.ref),
          probeUrl: server.client_latency_probe_url,
          label: String(server.label || "Servidor").slice(0, 128),
          country_code: String(server.country_code || item.country_code || "").toUpperCase(),
          country_name: String(server.country_name || item.country_name || ""),
          state_code: String(server.state_code || item.state_code || "").toUpperCase(),
          state_name: String(server.state_name || item.state_name || ""),
          city: String(server.city || item.city || ""),
          latency_ms: typeof server.latency?.value_ms === "number" && Number.isFinite(server.latency.value_ms)
            ? Math.max(0, Math.round(server.latency.value_ms)) : null,
          latency_kind: "estimated",
          recommended: server.recommended === true,
        })) : [],
      recommended: item.recommended === true,
      recommendation: item.recommendation || "",
      latency_ms: Number.isFinite(latency) ? latency : null,
      latency_kind: "estimated",
      display_label: locationLabel(item),
    };
  }

  async function fetchJson(path, options = {}, timeoutMs, timeoutCode, timeoutMessage) {
    const controller = new AbortController();
    const upstreamSignal = options.signal;
    const abortFromUpstream = () => controller.abort();

    if (upstreamSignal) {
      if (upstreamSignal.aborted) controller.abort();
      else upstreamSignal.addEventListener("abort", abortFromUpstream, {once: true});
    }

    const timer = window.setTimeout(() => controller.abort(), timeoutMs);

    try {
      const response = await nativeFetch(path, {
        ...options,
        headers: {
          Accept: "application/json",
          "X-Capivara-Auth-Area": "customer",
          ...(options.headers || {}),
        },
        credentials: "same-origin",
        cache: options.cache || "no-store",
        signal: controller.signal,
      });

      if (response.status === 401) {
        window.location.href = "/customer-login.html";
        throw clientError("Sessão encerrada.", "authentication_required", 401);
      }

      let data;
      try {
        data = await response.json();
      } catch (_error) {
        throw clientError(
          "O Controller retornou uma resposta inválida.",
          "invalid_json_response",
          502
        );
      }

      if (!response.ok) {
        throw clientError(
          data?.message || data?.error || `Erro HTTP ${response.status}`,
          data?.code || "request_failed",
          response.status
        );
      }

      return data;
    } catch (error) {
      if (error?.name === "AbortError" && !upstreamSignal?.aborted) {
        throw clientError(timeoutMessage, timeoutCode, 504);
      }
      throw error;
    } finally {
      window.clearTimeout(timer);
      upstreamSignal?.removeEventListener?.("abort", abortFromUpstream);
    }
  }

  async function loadRuntimes(game, options = {}) {
    try {
      return await fetchJson(
        `/api/catalog/runtimes?game=${encodeURIComponent(game)}`,
        options,
        CATALOG_TIMEOUT_MS,
        "runtime_catalog_timeout",
        "A consulta de ambientes excedeu o tempo limite. Tente novamente."
      );
    } catch (error) {
      if (error?.code === "runtime_catalog_timeout") {
        setPlacementStatus(
          "error",
          "A consulta de ambientes demorou demais. Tente novamente."
        );
      }
      throw error;
    }
  }

  async function loadRegions(context = {}, options = {}) {
    setPlacementStatus("checking", "Verificando servidores disponíveis...");

    const coords = await requestCoordinates();
    const params = new URLSearchParams();
    const game = String(context.game || "").trim().toLowerCase();
    const contract = String(context.contract || context.contract_id || "").trim();
    const runtime = String(context.runtime || context.runtime_id || "").trim();

    if (game) params.set("game", game);
    if (contract) params.set("contract", contract);
    if (runtime) params.set("runtime", runtime);
    if (coords) {
      params.set("latitude", String(coords.latitude));
      params.set("longitude", String(coords.longitude));
    }

    const suffix = params.toString() ? `?${params}` : "";
    let data;

    try {
      data = await fetchJson(
        `/api/customer/placement/locations${suffix}`,
        options,
        PLACEMENT_TIMEOUT_MS,
        "placement_timeout",
        "A verificação dos servidores excedeu o tempo limite. Tente novamente."
      );
    } catch (error) {
      if (error?.name === "AbortError" && options.signal?.aborted) throw error;
      if (error?.code === "placement_timeout") {
        setPlacementStatus(
          "error",
          "Não foi possível concluir a verificação dos servidores. Tente novamente."
        );
      } else if (error?.code !== "authentication_required") {
        setPlacementStatus("error", "Falha ao verificar servidores disponíveis.");
      }
      throw error;
    }

    const locations = Array.isArray(data?.locations) ? data.locations : [];
    const available = locations.filter(item => item.availability === "available");

    if (!available.length) {
      const message = locations.length
        ? "Nenhum servidor está disponível para este jogo nesta região no momento."
        : "Nenhum servidor elegível foi localizado para este jogo no momento.";
      setPlacementStatus("unavailable", message);
      throw clientError(message, "placement_no_available_agent", 503);
    }

    const regions = available.map(publicRegion);
    const serverCount = regions.reduce((count, region) => count + region.servers.length, 0);
    setPlacementStatus(
      "available",
      serverCount ? `${serverCount} ${serverCount === 1 ? "servidor elegível" : "servidores elegíveis"}. Escolha uma localização na lista.`
        : "Regiões disponíveis. O Controller selecionará um Agent elegível."
    );

    return {regions};
  }

  window.CapivaraPlacementClient = Object.freeze({
    loadRuntimes,
    loadRegions,
    status() {
      return placementStatusState;
    },
  });
})();
