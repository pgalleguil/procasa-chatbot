(() => {
  "use strict";
  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
  const state = { facets: null, result: null, searchId: null, demandRequestId: null, draftQuery: "", awaitingConfirmation: false, previewParsed: null, filterTab: "all", view: "list", selected: new Set(), sourceOrder: [], selectedSourceGroups: new Set(), yapoEnabled: false, pollTimer: null, toastTimer: null };
  const api = async (path, options = {}) => {
    const response = await fetch(path, { cache: "no-store", ...options, headers: { "Content-Type": "application/json", ...(options.headers || {}) } });
    const isJson = (response.headers.get("content-type") || "").includes("application/json");
    const data = isJson ? await response.json() : await response.text();
    if (!response.ok) throw new Error(isJson ? data.detail || data.message || `Error ${response.status}` : `Error ${response.status}`);
    return data;
  };
  const el = (tag, className, text) => { const node = document.createElement(tag); if (className) node.className = className; if (text !== undefined) node.textContent = text; return node; };
  const delay = milliseconds => new Promise(resolve => setTimeout(resolve, milliseconds));
  const number = value => value === null || value === undefined || value === "" || !Number.isFinite(Number(value)) ? null : Number(value);
  const formatCLP = value => value === null ? "" : "$" + Math.round(value).toLocaleString("es-CL");
  const formatUF = value => value === null ? "" : "UF " + Number(value).toLocaleString("es-CL", { maximumFractionDigits: 2 });
  const showToast = (message, error = false) => {
    const toast = $("#toast"); toast.textContent = message; toast.classList.toggle("error", error); toast.classList.add("show");
    clearTimeout(state.toastTimer); state.toastTimer = setTimeout(() => toast.classList.remove("show"), 3800);
  };
  const setProgress = (title, message, percent, stage, done = false) => {
    $("#processing-title").textContent = title; $("#processing-text").textContent = message;
    $("#progress-fill").style.width = `${Math.max(0, Math.min(100, percent || 0))}%`;
    $("#progress-value").textContent = `${Math.max(0, Math.min(100, percent || 0))}%`;
    $("#progress-stage").textContent = stage || "Procesando";
    $(".spinner").classList.toggle("done", done);
    $("#processing-panel").classList.toggle("hidden", done && state.result === null);
  };
  const makeChoices = (containerId, items, name, checked = false) => {
    const root = $(containerId); root.replaceChildren(); root.classList.remove("empty-list");
    if (!items.length) { root.classList.add("empty-list"); root.textContent = "No hay valores en el catálogo."; return; }
    for (const item of items) {
      const label = el("label", "check-option");
      const input = document.createElement("input"); input.type = "checkbox"; input.name = name; input.value = item.name; input.checked = checked;
      const text = el("span", "", item.name); const count = el("small", "", Number(item.count || 0).toLocaleString("es-CL"));
      label.append(input, text, count); root.append(label);
    }
  };
  const loadFacets = async () => {
    const [facets, status] = await Promise.all([api("/api/facets"), api("/api/status")]);
    state.facets = facets; state.engineStatus = status;
    makeChoices("#commune-options", state.facets.communes, "commune");
    makeChoices("#type-options", state.facets.property_types, "property-type");
    makeChoices("#source-options", state.facets.sources, "source", true);
    state.sourceOrder = state.facets.source_groups.map(item => item.key);
    state.selectedSourceGroups = new Set(state.sourceOrder);
    renderSourcePriority();
    $("#commune-count").textContent = `${state.facets.communes.length} disponibles`;
    const catalog = status.catalog || {};
    const syncDate = catalog.last_successful_sync_at ? new Date(catalog.last_successful_sync_at).toLocaleString("es-CL") : "sin fecha de sincronización";
    const ageText = catalog.age_hours === null || catalog.age_hours === undefined ? "" : ` · ${catalog.age_hours} h de antigüedad`;
    $("#catalog-info").textContent = `${state.facets.rows.toLocaleString("es-CL")} fichas · ${catalog.source || "origen local no informado"} · ${syncDate}${ageText}`;
    $("#catalog-info").title = catalog.path || "";
    const warning = $("#catalog-warning");
    if (status.catalog_sync_warning) {
      warning.textContent = `La cartera no se actualizó desde Prop360 al iniciar. ${status.catalog_sync_warning} Se están mostrando ${syncDate}${ageText}.`;
      warning.classList.remove("hidden");
    } else {
      warning.textContent = "";
      warning.classList.add("hidden");
    }
    const uf = status.uf_conversion;
    $("#uf-info").textContent = uf ? `UF SII: $${Math.round(uf.rate).toLocaleString("es-CL")} · ${uf.date}` : "UF SII: no disponible hoy";
    await loadVerificationSummary();
  };
  const renderSourcePriority = () => {
    const root = $("#source-priority-options"); if (!root) return; root.replaceChildren();
    const byKey = new Map((state.facets?.source_groups || []).map(item => [item.key, item]));
    state.sourceOrder.forEach((key, index) => {
      const item = byKey.get(key); if (!item) return;
      const row = el("div", "source-priority-row");
      const label = el("label", "source-priority-choice"); const input = document.createElement("input");
      input.type = "checkbox"; input.name = "source-group"; input.value = key; input.checked = state.selectedSourceGroups.has(key);
      input.setAttribute("aria-label", `Incluir ${item.name}`);
      input.addEventListener("change", () => { input.checked ? state.selectedSourceGroups.add(key) : state.selectedSourceGroups.delete(key); });
      label.append(input, el("span", "", item.name), el("small", "", Number(item.count || 0).toLocaleString("es-CL")));
      const controls = el("span", "priority-move-controls");
      [["up", "↑", "Subir"], ["down", "↓", "Bajar"]].forEach(([direction, glyph, verb]) => {
        const button = el("button", "priority-move", glyph); button.type = "button";
        button.disabled = direction === "up" ? index === 0 : index === state.sourceOrder.length - 1;
        button.setAttribute("aria-label", `${verb} ${item.name}`); button.title = `${verb} prioridad`;
        button.addEventListener("click", () => { const next = direction === "up" ? index - 1 : index + 1; [state.sourceOrder[index], state.sourceOrder[next]] = [state.sourceOrder[next], state.sourceOrder[index]]; renderSourcePriority(); });
        controls.append(button);
      });
      row.append(label, controls); root.append(row);
    });
  };
  const loadVerificationSummary = async () => {
    try {
      const data = await api("/api/verification/stats"); const lines = [];
      for (const [portal, counts] of Object.entries(data.by_portal || {})) {
        lines.push(`${portal}: ${counts.current || 0} vigentes · ${counts.link_modified || 0} enlace actualizado · ${counts.removed || 0} eliminados · ${counts.blocked || 0} bloqueados · ${counts.connection_error || 0} errores de conexión · ${counts.portal_error || 0} error del portal · ${counts.pending || 0} pendientes (${counts.checked_total || 0}/${counts.catalog_total || 0} revisados)`);
      }
      const pending = Object.values(data.by_portal || {}).reduce((sum, counts) => sum + Number(counts.pending || 0), 0);
      const checked = Object.values(data.by_portal || {}).reduce((sum, counts) => sum + Number(counts.checked_total || 0), 0);
      $("#verification-summary").textContent = `Vigencia: ${checked.toLocaleString("es-CL")} revisados · ${pending.toLocaleString("es-CL")} pendientes`;
      $("#verification-summary").title = `Conteo actualizado ${new Date(data.checked_at).toLocaleString("es-CL")}`;
      $("#verification-report").replaceChildren(...(lines.length ? lines.map(line => el("p", "", line)) : [el("p", "", "Sin anuncios en el catálogo.")]));
    } catch { $("#verification-summary").textContent = "Vigencia: no disponible"; }
  };
  const allChecked = name => $$(`input[name="${name}"]:checked`).map(input => input.value);
  const readAttributes = selector => Object.fromEntries($$(selector).filter(input => input.value !== "").map(input => [input.dataset.attrMin || input.dataset.attrMax, number(input.value)]));
  const splitFeatures = selector => $(selector).value.split(",").map(s => s.trim()).filter(Boolean).slice(0, 20);
  const collectFilters = () => {
    const filters = {
      operation: $("#operation").value || null,
      region: $("#region-filter").value.trim() || null,
      communes: allChecked("commune"),
      property_types: allChecked("property-type"),
      source_portals: allChecked("source"),
      source_portals_filter_enabled: true,
      source_groups: state.sourceOrder.filter(key => state.selectedSourceGroups.has(key)),
      source_order: [...state.sourceOrder],
      min_price_clp: $("#price-currency").value === "CLP" ? number($("#price-min").value) : null,
      max_price_clp: $("#price-currency").value === "CLP" ? number($("#price-max").value) : null,
      min_price_uf: $("#price-currency").value === "UF" ? number($("#price-min").value) : null,
      max_price_uf: $("#price-currency").value === "UF" ? number($("#price-max").value) : null,
      minimum_attributes: readAttributes("[data-attr-min]"),
      maximum_attributes: readAttributes("[data-attr-max]"),
      required_features: splitFeatures("#required-features"),
      excluded_features: splitFeatures("#excluded-features"),
      preferred_features: splitFeatures("#preferred-features")
    };
    if (!filters.operation) delete filters.operation;
    if (!filters.min_price_clp) delete filters.min_price_clp;
    if (!filters.max_price_clp) delete filters.max_price_clp;
    if (!filters.min_price_uf) delete filters.min_price_uf;
    if (!filters.max_price_uf) delete filters.max_price_uf;
    if (!filters.region) delete filters.region;
    return filters;
  };
  const setQuerySummary = (profile, submittedFilters, parsed = {}) => {
    const box = $("#query-summary"); box.replaceChildren();
    const chips = [];
    chips.push(["Operación", profile.operation === "arriendo" ? "Arriendo" : "Venta"]);
    const communes = submittedFilters.communes?.length ? submittedFilters.communes : profile.comunas.length < state.facets.communes.length ? profile.comunas : [];
    if (communes.length) chips.push(["Comuna", communes.join(", ")]);
    if (profile.region) chips.push(["Región", profile.region]);
    const types = submittedFilters.property_types?.length ? submittedFilters.property_types : profile.property_types.length < state.facets.property_types.length ? profile.property_types : [];
    if (types.length) chips.push(["Tipo", types.join(", ")]);
    const sources = submittedFilters.source_portals || [];
    if (sources.length && sources.length < state.facets.sources.length) chips.push(["Fuentes", sources.join(", ")]);
    const groups = submittedFilters.source_groups || [];
    if (groups.length < state.facets.source_groups.length) chips.push(["Origen", groups.map(key => state.facets.source_groups.find(item => item.key === key)?.name || key).join(", ") || "ninguno"]);
    if (submittedFilters.source_order?.length) chips.push(["Prioridad", submittedFilters.source_order.map(key => state.facets.source_groups.find(item => item.key === key)?.name || key).join(" → ")]);
    const isUf = submittedFilters.max_price_uf || profile.max_price_uf;
    const maxPrice = isUf ? (submittedFilters.max_price_uf || profile.max_price_uf) : (submittedFilters.max_price_clp || (profile.max_price_clp < 100000000000 ? profile.max_price_clp : null));
    const minPrice = isUf ? (submittedFilters.min_price_uf || profile.min_price_uf) : (submittedFilters.min_price_clp || profile.min_price_clp);
    if (minPrice || maxPrice) chips.push([`Precio ${isUf ? "UF" : "CLP"}`, `${minPrice || "sin mínimo"} – ${maxPrice || "sin máximo"}`]);
    if (profile.minimum_attributes?.bedrooms) chips.push(["Dormitorios", `desde ${profile.minimum_attributes.bedrooms}`]);
    if (profile.minimum_attributes?.bathrooms) chips.push(["Baños", `desde ${profile.minimum_attributes.bathrooms}`]);
    if (profile.required_features?.length) chips.push(["Incluye", profile.required_features.join(", ")]);
    if (profile.preferred_features?.length) chips.push(["Preferencias", profile.preferred_features.join(", ")]);
    for (const [label, value] of chips) { const chip = el("span", "summary-chip"); chip.append(el("strong", "", `${label}:`), document.createTextNode(` ${value}`)); box.append(chip); }
    box.classList.toggle("hidden", !chips.length);
  };
  const setSearchBusy = busy => {
    $("#search-button").disabled = busy || !state.facets;
    $("#query").disabled = busy;
    $("#refresh-catalog").disabled = busy;
    $("#reload-catalog-bottom").disabled = busy;
    $("#sync-procasa-catalog").disabled = busy;
    $("#verification-refresh").disabled = busy;
  };
  const applyParsed = parsed => {
    if (parsed.operation && !$("#operation").value) $("#operation").value = parsed.operation;
    if (parsed.region && !$("#region-filter").value) $("#region-filter").value = parsed.region;
    if (parsed.comunas?.length && !allChecked("commune").length) {
      const selected = new Set(parsed.comunas.map(value => value.toLocaleLowerCase("es-CL")));
      $$('input[name="commune"]').forEach(input => { input.checked = selected.has(input.value.toLocaleLowerCase("es-CL")); });
    }
    if (parsed.property_types?.length && !allChecked("property-type").length) {
      const selected = new Set(parsed.property_types.map(value => value.toLocaleLowerCase("es-CL")));
      $$('input[name="property-type"]').forEach(input => { input.checked = selected.has(input.value.toLocaleLowerCase("es-CL")); });
    }
    if (parsed.max_price_clp && !$("#price-max").value) $("#price-max").value = String(parsed.max_price_clp);
    if (parsed.min_price_clp && !$("#price-min").value) $("#price-min").value = String(parsed.min_price_clp);
    if (parsed.max_price_uf || parsed.min_price_uf) {
      $("#price-currency").value = "UF";
      if (parsed.max_price_uf && !$("#price-max").value) $("#price-max").value = String(parsed.max_price_uf);
      if (parsed.min_price_uf && !$("#price-min").value) $("#price-min").value = String(parsed.min_price_uf);
    }
    $$('[data-attr-min]').forEach(input => { if (!input.value && parsed.minimum_attributes?.[input.dataset.attrMin] !== undefined) input.value = parsed.minimum_attributes[input.dataset.attrMin]; });
    if (!$("#required-features").value) $("#required-features").value = (parsed.required_features || []).join(", ");
    if (!$("#excluded-features").value) $("#excluded-features").value = (parsed.excluded_features || []).join(", ");
    if (!$("#preferred-features").value) $("#preferred-features").value = (parsed.preferred_features || []).join(", ");
  };
  const resetCriteriaForNewQuery = () => {
    $("#operation").value = "";
    $("#region-filter").value = "";
    $$('input[name="commune"],input[name="property-type"]').forEach(input => { input.checked = false; });
    $("#price-currency").value = "CLP";
    $("#price-min").value = ""; $("#price-max").value = "";
    $$('[data-attr-min],[data-attr-max]').forEach(input => { input.value = ""; });
    $("#required-features").value = "";
    $("#excluded-features").value = "";
    $("#preferred-features").value = "";
    state.awaitingConfirmation = false; state.demandRequestId = null; state.draftQuery = "";
    state.previewParsed = null; state.result = null; state.searchId = null; state.selected.clear();
    $("#demand-review").classList.add("hidden");
    $("#search-button-label").textContent = "Revisar criterios";
    $("#archive-search").disabled = true;
    $("#query-summary").replaceChildren(); $("#query-summary").classList.add("hidden");
    $("#results-list").replaceChildren(); $("#results-toolbar").classList.add("hidden");
    $("#result-footnote").classList.add("hidden"); $("#empty-state").classList.remove("hidden");
    $("#results-title").textContent = "Tus resultados aparecerán aquí";
    $("#results-subtitle").textContent = "Describe la búsqueda y aplica los filtros necesarios.";
    setProgress("Nueva solicitud", "Se limpiaron los filtros de la búsqueda anterior; revisa los criterios interpretados.", 100, "Lista para revisar", true);
  };
  const pollJob = async (jobId, title, onDone) => {
    clearTimeout(state.pollTimer);
    const poll = async () => {
      try {
        const job = await api(`/api/jobs/${encodeURIComponent(jobId)}`);
        if (job.status === "error") throw new Error(job.error || job.message || "El procesamiento falló.");
        const percent = job.status === "done" ? 100 : Math.max(7, job.progress || 9);
        setProgress(title, job.message || "Procesando en este equipo…", percent, job.status === "queued" ? "En cola" : "Procesando");
        if (job.status === "done") { await onDone(job.result); return; }
        state.pollTimer = setTimeout(poll, 550);
      } catch (error) { setSearchBusy(false); setProgress("No se pudo completar", error.message, 100, "Error"); showToast(error.message, true); }
    };
    await poll();
  };
  const runSearch = async () => {
    const query = $("#query").value.trim();
    if (state.draftQuery && query !== state.draftQuery) resetCriteriaForNewQuery();
    const narrowedSources = allChecked("source").length < (state.facets?.sources.length || 0) || state.selectedSourceGroups.size < (state.sourceOrder.length || 0);
    const hasCriteria = allChecked("commune").length || allChecked("property-type").length || narrowedSources || $("#operation").value || $("#region-filter").value || $("#price-min").value || $("#price-max").value || $("#required-features").value || $("#preferred-features").value || $("#excluded-features").value || $$(("[data-attr-min],[data-attr-max]")).some(input => input.value);
    if (!query && !hasCriteria) { showToast("Escribe una búsqueda o selecciona al menos un filtro.", true); return; }
    const filters = collectFilters(); setSearchBusy(true); state.result = null;
    try {
      if (state.awaitingConfirmation && query !== state.draftQuery) {
        state.awaitingConfirmation = false; state.demandRequestId = null;
        $("#archive-search").disabled = true;
        $("#search-button-label").textContent = "Revisar criterios";
      }
      if (!state.awaitingConfirmation) {
        setProgress("Interpretando solicitud…", "Revisa la operación, ubicación, presupuesto y características antes de ejecutar.", 12, "Revisión");
        const draft = await api("/api/demand/interpret", { method: "POST", body: JSON.stringify({ query, filters, limit: Number($("#result-limit").value || 10) }) });
        state.demandRequestId = draft.request_id; state.draftQuery = query; state.previewParsed = draft.parsed; state.awaitingConfirmation = true;
        $("#archive-search").disabled = true;
        applyParsed(draft.parsed);
        $("#search-button-label").textContent = "Confirmar y buscar";
        const requirements = [];
        if (draft.review.operation_required && !$("#operation").value) requirements.push("selecciona venta o arriendo");
        requirements.push("confirma o corrige los filtros de la columna izquierda");
        $("#demand-review").textContent = `Solicitud guardada localmente. Antes de buscar, ${requirements.join(" y ")}. Las preferencias son flexibles; presupuesto y operación se aplican como límites obligatorios.`;
        $("#demand-review").classList.remove("hidden");
        setSearchBusy(false); setProgress("Revisa los criterios interpretados", "Edita los filtros y vuelve a pulsar «Confirmar y buscar».", 100, "Pendiente de confirmación", true);
        await loadHistory();
        return;
      }
      setProgress("Buscando propiedades…", "Aplicando requisitos obligatorios; el ranking semántico ordena solo las coincidencias admitidas.", 8, "Búsqueda");
      const response = await api(`/api/demand/${encodeURIComponent(state.demandRequestId)}/search`, { method: "POST", body: JSON.stringify({ filters, limit: Number($("#result-limit").value || 10) }) });
      setSearchBusy(true);
      await pollJob(response.job_id, "Buscando propiedades…", async result => {
        state.result = result; state.searchId = result.search_id; state.selected.clear(); state.filterTab = "all";
        $$('[data-result-tab]').forEach(button => button.classList.toggle("active", button.dataset.resultTab === "all"));
        setQuerySummary(result.profile, filters, response.parsed); renderResults(); setSearchBusy(false);
        state.awaitingConfirmation = false; $("#search-button-label").textContent = "Revisar criterios";
        $("#yapo-force-search").disabled = !state.demandRequestId || !state.yapoEnabled;
        $("#archive-search").disabled = false;
        if (result.yapo_message) showToast(result.yapo_message, Boolean(result.yapo_job?.state === "FAILED"));
        setProgress(result.yapo_job?.state === "PENDING" ? "Resultados locales listos" : "Búsqueda lista", `${result.compatible_count} compatibles · ${result.review_count} pendientes · ${result.elapsed_ms} ms`, 100, result.yapo_job?.state === "PENDING" ? "Yapo pendiente de certificación" : "Listo", true);
        $("#demand-review").classList.add("hidden");
        await loadHistory();
      });
    } catch (error) { setSearchBusy(false); setProgress("No se pudo buscar", error.message, 100, "Error"); showToast(error.message, true); }
  };
  const priceText = card => {
    const clp = number(card.price_clp); const uf = number(card.price_uf);
    const currency = (card.price_currency || "").toUpperCase();
    if (currency === "UF" && uf !== null) return { main: formatUF(uf), alternate: clp !== null ? `${formatCLP(clp)} · conversión ${card.price_conversion_source || "con tasa fechada"} ${card.price_conversion_date || ""}`.trim() : "Conversión a CLP no disponible" };
    if (currency === "CLP" && clp !== null) return { main: formatCLP(clp), alternate: uf !== null ? `${formatUF(uf)} · conversión ${card.price_conversion_source || "con tasa fechada"} ${card.price_conversion_date || ""}`.trim() : "" };
    if (clp !== null) return { main: formatCLP(clp), alternate: uf !== null ? formatUF(uf) : (currency === "UF" && card.price_was_converted ? "Conversión de snapshot" : "") };
    if (uf !== null) return { main: formatUF(uf), alternate: "Monto CLP no disponible" };
    return { main: "Precio no informado", alternate: "Revisar publicación" };
  };
  const verificationLabel = card => {
    if (card.historical) return "Ficha histórica · sin vigencia actual";
    if (String(card.source_type || "").toLowerCase() === "procasa") {
      if (card.internal_available && card.source_update_fresh) return "En cartera PROCASA · disponible según Prop360";
      if (card.internal_availability_state === "AVAILABLE_PER_PROP360") return "Prop360 indica disponible · actualizar dato";
      return "Disponibilidad interna pendiente";
    }
    if (card.commercially_verified) return card.ad_status === "LINK_MODIFIED" ? "Vigente · enlace actualizado" : "Vigente · precio verificado";
    if (card.ad_status === "CURRENT" || card.ad_status === "LINK_MODIFIED") return "Publicación vigente · precio pendiente";
    if (card.ad_status === "BLOCKED") return card.verification_detail?.includes("ROBOTS") ? "Bloqueado por política del portal" : "Portal bloqueó el acceso";
    if (card.ad_status === "CONNECTION_ERROR") return "Error de conexión · pendiente";
    if (card.ad_status === "PORTAL_ERROR") return "Error temporal del portal";
    if (card.ad_status === "REMOVED") return "Anuncio eliminado";
    if (card.ad_status === "EXPIRED") return "Anuncio expirado";
    const labels = { INTERNAL_SOURCE_URL_NOT_PUBLIC: "Fuente interna sin enlace público", NO_STABLE_LISTING_ID: "Identidad del anuncio pendiente", NO_PUBLIC_SOURCE_URL: "Sin enlace público", ROBOTS_POLICY_UNAVAILABLE: "Política del portal no disponible" };
    return labels[card.verification_detail] || "Pendiente de verificación";
  };
  const addMeta = (container, text) => { if (text) container.append(el("span", "meta-item", text)); };
  const cardElement = card => {
    const article = el("article", "property-card"); article.dataset.key = card.listing_key;
    const photoWrap = el("div", "photo-wrap");
    if (card.photos?.length) {
      let photoIndex = 0;
      const image = el("img", "property-photo"); image.src = card.photos[photoIndex]; image.alt = `Fotografía de ${card.title || "propiedad"}`; image.loading = "lazy"; image.referrerPolicy = "no-referrer";
      image.addEventListener("error", () => { photoWrap.replaceChildren(photoPlaceholder()); }); photoWrap.append(image);
      if (card.photos.length > 1) {
        const counter = el("span", "photo-number", `1 / ${card.photos.length} fotos`); photoWrap.append(counter);
        const changePhoto = step => { photoIndex = (photoIndex + step + card.photos.length) % card.photos.length; image.src = card.photos[photoIndex]; counter.textContent = `${photoIndex + 1} / ${card.photos.length} fotos`; };
        const previous = el("button", "photo-nav photo-prev", "‹"); previous.type = "button"; previous.setAttribute("aria-label", "Fotografía anterior"); previous.addEventListener("click", () => changePhoto(-1));
        const next = el("button", "photo-nav photo-next", "›"); next.type = "button"; next.setAttribute("aria-label", "Fotografía siguiente"); next.addEventListener("click", () => changePhoto(1));
        photoWrap.append(previous, next);
      }
    } else photoWrap.append(photoPlaceholder());
    const content = el("div", "card-content");
    const topline = el("div", "card-topline");
    const title = el("h3", "property-title", card.title || card.property_type || "Propiedad sin título");
    const isProcasa = String(card.source_type || "").toLowerCase() === "procasa";
    const badgeTone = card.commercially_verified ? "compatible" : card.ad_status === "BLOCKED" && !isProcasa ? "blocked" : "review";
    const badgeText = card.grupo === "review" && card.ajuste === "Datos obligatorios pendientes" ? "Requisitos por confirmar" : verificationLabel(card);
    const badge = el("span", `status-badge ${badgeTone}`, badgeText);
    const checkbox = document.createElement("input"); checkbox.type = "checkbox"; checkbox.className = "select-property"; checkbox.checked = state.selected.has(card.listing_key); checkbox.setAttribute("aria-label", `Seleccionar ${title.textContent}`);
    checkbox.addEventListener("change", () => { checkbox.checked ? state.selected.add(card.listing_key) : state.selected.delete(card.listing_key); updateSelection(); });
    topline.append(title, badge, checkbox); content.append(topline);
    const price = priceText(card); const priceLine = el("div", "price-line"); priceLine.append(el("strong", "price-main", price.main)); if (price.alternate) priceLine.append(el("span", "price-alt", price.alternate)); content.append(priceLine);
    const meta = el("div", "property-meta");
    addMeta(meta, card.commune); addMeta(meta, card.sector && card.sector !== "Sector no informado" ? card.sector : "");
    addMeta(meta, card.attributes_display); if (card.operation) addMeta(meta, card.operation);
    if (Number.isFinite(Number(card.match_percent))) addMeta(meta, `Requisitos con evidencia: ${card.match_confirmed}/${card.match_total} · ${card.match_percent}%`);
    if (card.source_updated_at) addMeta(meta, `Prop360 actualizado: ${new Date(card.source_updated_at).toLocaleDateString("es-CL")}`);
    if (card.last_verified_at) addMeta(meta, `Página pública revisada: ${new Date(card.last_verified_at).toLocaleString("es-CL")}`);
    content.append(meta);
    if (card.description) content.append(el("p", "property-description", card.description));
    const featureText = (card.features_display || "").split(" · ").filter(Boolean).slice(0, 5);
    if (featureText.length) { const features = el("div", "feature-chips"); featureText.forEach(text => features.append(el("span", "feature-chip", text))); content.append(features); }
    const declaredEvidence = (card.coincidencias || []).find(item => /^(La ficha declara|La ficha describe|El anuncio declara|La descripción de fotografía respalda|La descripción automática de imagen sugiere)/.test(item));
    const unknownFeatures = (card.match_unknown || []).filter(item => /cercan|distancia|sector|tranquil|colegio|supermerc|metro|plaza|discoteca|barrio rojo|vista|playa|mar/i.test(item));
    if (declaredEvidence) content.append(el("p", "evidence-note unknown", `Evidencia pendiente de confirmar: ${declaredEvidence}`));
    else if (unknownFeatures.length) content.append(el("p", "evidence-note unknown", `Sin evidencia en la ficha: ${unknownFeatures.slice(0, 3).join("; ")}`));
    const bottom = el("div", "card-bottom"); const source = el("div", "source-line");
    source.append(el("span", "source-pill", card.source_group_label || "Anunciante sin clasificar"));
    if (isProcasa && card.procasa_office) source.append(el("span", "source-pill", card.procasa_office));
    source.append(el("span", "source-pill", card.source_portal || card.source_type || "Fuente sin identificar"));
    if (card.geo?.verified) source.append(el("span", "source-pill", "Ubicación verificada"));
    bottom.append(source); const links = el("div", "card-links");
    if (card.url) { const link = el("a", "card-link", "Ver anuncio ↗"); link.href = card.url; link.target = "_blank"; link.rel = "noopener noreferrer"; links.append(link); }
    (card.alternate_urls || []).slice(1, 3).forEach((url, index) => { const link = el("a", "card-link", `Otra fuente ${index + 1} ↗`); link.href = url; link.target = "_blank"; link.rel = "noopener noreferrer"; links.append(link); });
    const detailsButton = el("button", "detail-toggle", "Coincidencias +"); detailsButton.type = "button"; links.append(detailsButton); bottom.append(links); content.append(bottom);
    const details = el("div", "property-details hidden"); details.append(el("strong", "", "Coincidencias registradas"));
    const matched = el("ul", "reason-list"); (card.coincidencias || []).forEach(item => matched.append(el("li", "", item))); details.append(matched);
    details.append(el("strong", "", "Cobertura de requisitos"));
    details.append(el("span", "", `${card.match_confirmed}/${card.match_total} criterios con evidencia explícita · ${card.match_percent}% (no es una probabilidad del modelo).`));
    if (card.match_unknown?.length) { const unknown = el("ul", "reason-list"); card.match_unknown.forEach(item => unknown.append(el("li", "", `Sin evidencia: ${item}`))); details.append(unknown); }
    details.append(el("strong", "", "Estado de revisión")); details.append(el("span", "", card.estado || "Revisar ficha"));
    if (isProcasa) {
      details.append(el("strong", "", "Disponibilidad comercial interna"));
      details.append(el("span", "", `${card.internal_availability_state || "Sin estado Prop360"} · ${card.source_updated_at ? `actualizado ${new Date(card.source_updated_at).toLocaleString("es-CL")} (${card.source_update_field || "campo de fecha no guardado en el snapshot"})` : "fecha de actualización desconocida"}`));
      details.append(el("strong", "", "Publicación externa"));
      details.append(el("span", "", `${card.ad_status || "PENDING"} · ${card.verification_detail || "sin comprobación pública"} · estado Prop360: ${card.publication_state || "UNKNOWN"}`));
      details.append(el("strong", "", "Precio desde cartera"));
      details.append(el("span", "", `${card.price_verified ? "Precio y moneda válidos según Prop360" : "Precio pendiente de revisión en Prop360"}${card.price_conversion_source ? ` · conversión ${card.price_conversion_source} del ${card.price_conversion_date}` : ""}${card.price_status ? ` (${card.price_status})` : ""}`));
      details.append(el("strong", "", "Galería fotográfica"));
      const galleryStatus = card.photo_gallery_status || "NOT_FETCHED";
      details.append(el("span", "", `${galleryStatus} · ${Number(card.photo_count_total || card.photos?.length || 0)} referencias${card.photo_gallery_checked_at ? ` · revisada ${new Date(card.photo_gallery_checked_at).toLocaleString("es-CL")}` : ""} · integridad ${card.photo_gallery_completeness || "UNKNOWN"}`));
      const mediaControls = el("div", "media-controls");
      const refreshPhotos = el("button", "detail-toggle", "Recuperar galería"); refreshPhotos.type = "button";
      refreshPhotos.disabled = !card.property_code;
      const mediaProgress = el("span", "media-progress", "Acción manual; no se consulta al buscar.");
      const pauseMedia = el("button", "detail-toggle", "Pausar"); pauseMedia.type = "button"; pauseMedia.hidden = true;
      const resumeMedia = el("button", "detail-toggle", "Reanudar"); resumeMedia.type = "button"; resumeMedia.hidden = true;
      const cancelMedia = el("button", "detail-toggle", "Cancelar"); cancelMedia.type = "button"; cancelMedia.hidden = true;
      let mediaJobId = null;
      const pollMediaJob = async () => {
        if (!mediaJobId) return;
        const terminal = new Set(["COMPLETED", "PARTIAL", "FAILED", "CANCELLED"]);
        for (let attempt = 0; attempt < 600; attempt += 1) {
          const job = await api(`/api/media/jobs/${encodeURIComponent(mediaJobId)}`);
          mediaProgress.textContent = `Galería ${job.status}${job.message ? ` · ${job.message}` : ""}`;
          pauseMedia.hidden = !["PENDING", "RUNNING"].includes(job.status);
          cancelMedia.hidden = !["PENDING", "RUNNING", "PAUSED"].includes(job.status);
          resumeMedia.hidden = job.status !== "PAUSED";
          if (terminal.has(job.status) || job.status === "PAUSED") {
            refreshPhotos.disabled = false;
            if (["COMPLETED", "PARTIAL"].includes(job.status)) {
              const params = new URLSearchParams({ listing_key: card.listing_key });
              const media = await api(`/api/media/properties/${encodeURIComponent(card.property_code)}?${params}`);
              card.photos = (media.images || []).map(item => item.url).filter(Boolean).slice(0, 6);
              card.photo_count_total = (media.images || []).length;
              card.photo_gallery_status = media.gallery_status;
              card.photo_gallery_completeness = media.gallery_completeness;
              card.photo_gallery_checked_at = media.gallery_checked_at;
              card.image_captions = media.image_captions || [];
              card.image_evidence = media.image_evidence || [];
              renderResults();
            }
            if (terminal.has(job.status)) { pauseMedia.hidden = true; resumeMedia.hidden = true; cancelMedia.hidden = true; }
            showToast(`Galería de ${card.property_code}: ${job.status}`);
            return;
          }
          await delay(900);
        }
        mediaProgress.textContent = "Trabajo guardado; usa la acción de consulta de estado para continuar.";
        refreshPhotos.disabled = false;
      };
      refreshPhotos.addEventListener("click", async () => {
        refreshPhotos.disabled = true; mediaProgress.textContent = "Encolando consulta pública acotada…";
        try {
          const job = await api(`/api/media/properties/${encodeURIComponent(card.property_code)}/refresh`, { method: "POST" });
          mediaJobId = job.job_id; await pollMediaJob();
        } catch (error) { refreshPhotos.disabled = false; mediaProgress.textContent = error.message; showToast(error.message, true); }
      });
      pauseMedia.addEventListener("click", async () => { try { await api(`/api/media/jobs/${mediaJobId}/control`, { method: "POST", body: JSON.stringify({ action: "pause" }) }); } catch (error) { showToast(error.message, true); } });
      cancelMedia.addEventListener("click", async () => { try { await api(`/api/media/jobs/${mediaJobId}/control`, { method: "POST", body: JSON.stringify({ action: "cancel" }) }); } catch (error) { showToast(error.message, true); } });
      resumeMedia.addEventListener("click", async () => { try { await api(`/api/media/jobs/${mediaJobId}/control`, { method: "POST", body: JSON.stringify({ action: "resume" }) }); resumeMedia.hidden = true; await pollMediaJob(); } catch (error) { showToast(error.message, true); } });
      mediaControls.append(refreshPhotos, pauseMedia, resumeMedia, cancelMedia, mediaProgress); details.append(mediaControls);
    } else {
      details.append(el("strong", "", "Verificación del anuncio")); details.append(el("span", "", `${verificationLabel(card)} · ${card.verification_detail || "Sin detalle"}`));
      details.append(el("strong", "", "Precio publicado")); details.append(el("span", "", `${card.price_verified ? "Moneda y monto comprobados en la página" : "Monto/moneda no comprobados; no ofrecer como alternativa confirmada"}${card.price_status ? ` (${card.price_status})` : ""}`));
    }
    if (card.motivos?.length) { details.append(el("strong", "", "Pendientes")); const reasons = el("ul", "reason-list"); card.motivos.forEach(item => reasons.append(el("li", "", item))); details.append(reasons); }
    const automaticEvidence = (card.image_evidence || []).filter(item => item.review_status === "AUTOMATIC" && item.evidence_id);
    if (automaticEvidence.length) {
      details.append(el("strong", "", "Observaciones automáticas de fotografías · pendientes de revisión humana"));
      for (const evidence of automaticEvidence) {
        const reviewRow = el("div", "image-evidence-review");
        reviewRow.append(el("span", "", `${evidence.feature_key}: ${evidence.value === true ? "se observa" : evidence.value === false ? "no se observa en esta imagen" : "indeterminado"} · fotografía ${evidence.image_id}`));
        for (const [decision, label] of [["confirm", "Confirmar observación"], ["reject", "Marcar incorrecta"], ["indeterminate", "No concluyente"]]) {
          const button = el("button", "detail-toggle", label); button.type = "button";
          button.addEventListener("click", async () => {
            button.disabled = true;
            try { const saved = await api(`/api/media/evidence/${encodeURIComponent(evidence.evidence_id)}/review`, { method: "POST", body: JSON.stringify({ decision }) }); evidence.review_status = saved.review_status; button.textContent = saved.review_status; showToast("Revisión registrada para esta fotografía. Repite la búsqueda para recalcular el match."); renderResults(); }
            catch (error) { button.disabled = false; showToast(error.message, true); }
          }); reviewRow.append(button);
        }
        details.append(reviewRow);
      }
    }
    detailsButton.addEventListener("click", () => { const open = details.classList.toggle("hidden") === false; detailsButton.textContent = open ? "Cerrar detalle" : "Coincidencias +"; });
    article.append(photoWrap, content, details);
    return article;
  };
  const photoPlaceholder = () => {
    const node = el("div", "photo-placeholder");
    const icon = document.createElementNS("http://www.w3.org/2000/svg", "svg"); icon.setAttribute("viewBox", "0 0 40 40"); icon.setAttribute("aria-hidden", "true");
    const path = document.createElementNS("http://www.w3.org/2000/svg", "path"); path.setAttribute("d", "M5 18 20 6l15 12M9 16v18h22V16M16 34V23h8v11M14 19h3m6 0h3"); icon.append(path);
    node.append(icon, el("span", "", "Fotografía no disponible")); return node;
  };
  const visibleResults = () => (state.result?.results || []).filter(card => state.filterTab === "all" || card.grupo === state.filterTab);
  const renderResults = () => {
    const result = state.result; const list = $("#results-list"); list.replaceChildren();
    if (!result) return;
    if (state.filterTab === "compatible" && !result.compatible_count && result.review_count) {
      state.filterTab = "review";
      $$('[data-result-tab]').forEach(button => button.classList.toggle("active", button.dataset.resultTab === "review"));
    }
    $("#processing-panel").classList.add("hidden"); $("#empty-state").classList.add("hidden"); $("#results-toolbar").classList.remove("hidden"); $("#result-footnote").classList.remove("hidden");
    $("#tab-all-count").textContent = result.results.length.toLocaleString("es-CL");
    $("#tab-compatible-count").textContent = result.compatible_count.toLocaleString("es-CL"); $("#tab-review-count").textContent = result.review_count.toLocaleString("es-CL");
    const totalReview = Number(result.review_candidates_count ?? result.review_count ?? 0);
    $("#results-title").textContent = result.archive_only ? "Catálogo histórico · consulta separada" : result.compatible_count ? `${result.compatible_count.toLocaleString("es-CL")} confirmadas · ${totalReview.toLocaleString("es-CL")} por revisar` : totalReview ? `0 confirmadas · ${totalReview.toLocaleString("es-CL")} candidatas por revisar` : "No hay candidatas para estos filtros";
    const methods = result.mode === "hybrid" ? "BGE-M3 + BM25" : "BM25"; const reranked = result.reranked ? " · reordenadas por Cross-Encoder" : "";
    const pending = result.review_count ? ` · ${result.review_count} pendientes visibles` : "";
    const outcomes = [`${result.candidates_checked || 0} candidatos evaluados`, `${result.removed_count || 0} anuncios eliminados confirmados`, `${result.blocked_count || 0} accesos bloqueados`, `${result.connection_error_count || 0} errores de conexión`, `${result.price_rejected_count || 0} precios comprobados sobre presupuesto`].join(" · ");
    const more = result.results_truncated ? ` · ${result.results.length} visibles; aumenta el máximo para revisar más candidatas` : "";
    const fullEvidence = result.results.filter(card => Number.isFinite(Number(card.match_total)) && Number(card.match_total) > 0 && card.match_confirmed === card.match_total).length;
    const evidenceSummary = result.results.some(card => Number(card.match_total) > 0) ? ` · evidencia completa en ficha: ${fullEvidence}/${result.results.length} visibles` : "";
    $("#results-subtitle").textContent = result.archive_only ? `${result.review_count} registros históricos · sin confirmar disponibilidad · búsqueda léxica local` : `${outcomes}${pending}${more}${evidenceSummary} · ${methods}${reranked} · ${result.elapsed_ms} ms`;
    $("#result-footnote").textContent = result.archive_only ? "Estas fichas se conservan para consulta histórica y no constituyen alternativas comerciales vigentes. Verifica publicación, precio y referencias antes de cualquier gestión." : "La cobertura cuenta requisitos explícitos respaldados por la ficha; no es una probabilidad. La cercanía descrita en el anuncio no equivale a distancia verificada por coordenadas.";
    for (const card of visibleResults()) list.append(cardElement(card));
    list.classList.toggle("hidden", state.view !== "list"); $("#map-view").classList.toggle("hidden", state.view !== "map");
    $("#export-button").disabled = state.selected.size === 0; updateSelection();
    if (state.view === "map") renderMap();
    if (!visibleResults().length) { const empty = el("p", "muted", result.candidate_pool_exhausted ? "Se agotaron los candidatos disponibles para esta búsqueda; no quedaron anuncios confirmados." : "No hay resultados en esta pestaña. Prueba otra pestaña o cambia los filtros."); list.append(empty); }
  };
  const updateSelection = () => { $("#selected-count").textContent = state.selected.size.toLocaleString("es-CL"); $("#export-button").disabled = state.selected.size === 0 || !state.searchId; };
  const renderMap = () => {
    const container = $("#map-view"); container.replaceChildren();
    const heading = el("div", "map-heading"); const text = el("div"); text.append(el("strong", "", "Plano de ubicaciones verificadas"), el("span", "", "Vista local · no consulta servicios cartográficos externos")); heading.append(text);
    const markers = visibleResults().filter(row => row.geo?.verified === true && Number.isFinite(row.geo.latitude) && Number.isFinite(row.geo.longitude));
    if (!markers.length) {
      const empty = el("div", "map-empty"); const message = el("div"); message.append(el("strong", "", "Este catálogo no incluye coordenadas verificadas"), document.createTextNode("Las propiedades no se ubican por dirección o comuna solamente. El plano aparecerá cuando el catálogo incluya coordenadas verificadas.")); empty.append(message); container.append(heading, empty); return;
    }
    const tools = el("div", "map-tools"); const zoomIn = el("button", "", "+"); zoomIn.type = "button"; zoomIn.setAttribute("aria-label", "Acercar"); const zoomOut = el("button", "", "−"); zoomOut.type = "button"; zoomOut.setAttribute("aria-label", "Alejar"); tools.append(zoomOut, zoomIn); heading.append(tools);
    const wrap = el("div", "map-svg-wrap"); const svgNS = "http://www.w3.org/2000/svg"; const svg = document.createElementNS(svgNS, "svg"); svg.setAttribute("viewBox", "0 0 800 450"); svg.setAttribute("role", "img"); svg.setAttribute("aria-label", "Plano local de propiedades con coordenadas verificadas");
    const lats = markers.map(m => m.geo.latitude), lons = markers.map(m => m.geo.longitude);
    let minLat = Math.min(...lats), maxLat = Math.max(...lats), minLon = Math.min(...lons), maxLon = Math.max(...lons);
    const latPad = Math.max((maxLat - minLat) * .12, .002), lonPad = Math.max((maxLon - minLon) * .12, .002); minLat -= latPad; maxLat += latPad; minLon -= lonPad; maxLon += lonPad;
    const spanLat = maxLat - minLat, spanLon = maxLon - minLon; const aspect = 760 / 410;
    if (spanLon / spanLat < aspect) { const target = spanLat * aspect; const extra = (target - spanLon) / 2; minLon -= extra; maxLon += extra; }
    else { const target = spanLon / aspect; const extra = (target - spanLat) / 2; minLat -= extra; maxLat += extra; }
    const points = markers.map((marker, i) => ({ marker, x: 45 + (marker.geo.longitude - minLon) / (maxLon - minLon) * 710, y: 25 + (maxLat - marker.geo.latitude) / (maxLat - minLat) * 390, number: i + 1 }));
    for (let i = 0; i <= 10; i++) {
      const x = 35 + i * 73, y = 20 + i * 41;
      const v = document.createElementNS(svgNS, "line"); v.setAttribute("x1", x); v.setAttribute("x2", x); v.setAttribute("y1", "15"); v.setAttribute("y2", "425"); v.setAttribute("class", "map-grid"); svg.append(v);
      const h = document.createElementNS(svgNS, "line"); h.setAttribute("x1", "35"); h.setAttribute("x2", "765"); h.setAttribute("y1", y); h.setAttribute("y2", y); h.setAttribute("class", "map-grid"); svg.append(h);
    }
    points.forEach(({ marker, x, y, number: n }) => {
      const group = document.createElementNS(svgNS, "g"); group.setAttribute("tabindex", "0"); group.setAttribute("role", "button"); group.setAttribute("aria-label", `${n}. ${marker.title || marker.commune}`);
      const circle = document.createElementNS(svgNS, "circle"); circle.setAttribute("cx", x); circle.setAttribute("cy", y); circle.setAttribute("r", "9"); circle.setAttribute("class", `map-marker ${marker.grupo}`); group.append(circle);
      const label = document.createElementNS(svgNS, "text"); label.setAttribute("x", x + 12); label.setAttribute("y", y + 3); label.setAttribute("class", "map-label"); label.textContent = `${n}. ${marker.commune || "Propiedad"}`; group.append(label);
      const focus = () => { $(".property-card[data-key=\"" + CSS.escape(marker.listing_key) + "\"]")?.scrollIntoView({ behavior: "smooth", block: "center" }); };
      group.addEventListener("click", focus); group.addEventListener("keydown", e => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); focus(); } }); svg.append(group);
    });
    let zoom = 1, centerX = 400, centerY = 225;
    const updateZoom = () => { const width = 800 / zoom, height = 450 / zoom; svg.setAttribute("viewBox", `${centerX - width / 2} ${centerY - height / 2} ${width} ${height}`); };
    zoomIn.addEventListener("click", () => { zoom = Math.min(zoom * 1.35, 8); updateZoom(); }); zoomOut.addEventListener("click", () => { zoom = Math.max(zoom / 1.35, 1); updateZoom(); });
    let drag = null; svg.addEventListener("pointerdown", e => { drag = { x: e.clientX, y: e.clientY, cx: centerX, cy: centerY }; svg.setPointerCapture(e.pointerId); svg.classList.add("dragging"); });
    svg.addEventListener("pointermove", e => { if (!drag) return; const rect = svg.getBoundingClientRect(); centerX = drag.cx - (e.clientX - drag.x) / rect.width * 800 / zoom; centerY = drag.cy - (e.clientY - drag.y) / rect.height * 450 / zoom; updateZoom(); });
    svg.addEventListener("pointerup", () => { drag = null; svg.classList.remove("dragging"); });
    wrap.append(svg); container.append(heading, wrap);
  };
  const loadHistory = async () => {
    try {
      const [items, demands] = await Promise.all([api("/api/history"), api("/api/demand/requests")]);
      const list = $("#history-list"); list.replaceChildren();
      if (!items.length && !demands.length) { list.append(el("p", "muted", "Todavía no hay búsquedas.")); return; }
      for (const demand of demands) {
        const button = el("button", "history-entry"); button.type = "button";
        button.append(el("strong", "", demand.query_text || "Solicitud inmobiliaria"));
        const summary = demand.result_summary || {};
        button.append(el("small", "", `${new Date(demand.updated_at).toLocaleString("es-CL", { dateStyle: "short", timeStyle: "short" })} · ${demand.state} · ${summary.compatible_count || 0} compatibles`));
        button.addEventListener("click", () => { $("#query").value = demand.query_text || ""; state.demandRequestId = null; state.awaitingConfirmation = false; $("#search-button-label").textContent = "Revisar criterios"; $("#demand-review").classList.add("hidden"); showToast("Solicitud recuperada. Revísala y vuelve a interpretarla antes de buscar."); });
        list.append(button);
      }
      for (const item of items) {
        const button = el("button", "history-entry"); button.type = "button"; const query = item.query || [item.profile.operation, item.profile.comunas?.join(", ")].filter(Boolean).join(" · ") || "Búsqueda sin texto";
        button.append(el("strong", "", query)); const date = new Date(item.created_at); const info = `${date.toLocaleString("es-CL", { dateStyle: "short", timeStyle: "short" })} · ${item.compatible_count + item.review_count} fichas`;
        button.append(el("small", "", info)); button.addEventListener("click", () => rerunHistory(item)); list.append(button);
      }
    } catch (error) { showToast(`No se pudo leer el historial: ${error.message}`, true); }
  };
  const profileFilters = profile => ({ operation: profile.operation, region: profile.region || "", communes: profile.comunas, property_types: profile.property_types, source_portals: profile.source_portals || [], source_portals_filter_enabled: profile.source_portals_filter_enabled ?? true, source_groups: profile.source_groups || state.facets.source_groups.map(item => item.key), source_order: profile.source_order || state.facets.source_groups.map(item => item.key), min_price_clp: profile.min_price_clp || null, max_price_clp: profile.max_price_clp < 100000000000 ? profile.max_price_clp : null, min_price_uf: profile.min_price_uf || null, max_price_uf: profile.max_price_uf || null, minimum_attributes: profile.minimum_attributes || {}, maximum_attributes: profile.maximum_attributes || {}, required_features: profile.required_features || [], excluded_features: profile.excluded_features || [], preferred_features: profile.preferred_features || [] });
  const fillFilters = profile => {
    $("#operation").value = profile.operation || ""; $("#query").value = profile.query || ""; $("#region-filter").value = profile.region || "";
    const applyChecks = (name, values) => { const set = new Set(values || []); $$(`input[name="${name}"]`).forEach(input => { input.checked = set.has(input.value); }); };
    applyChecks("commune", profile.comunas); applyChecks("property-type", profile.property_types); applyChecks("source", profile.source_portals);
    state.sourceOrder = profile.source_order || state.facets.source_groups.map(item => item.key);
    state.selectedSourceGroups = new Set(profile.source_groups || state.sourceOrder); renderSourcePriority();
    $("#result-limit").value = String(profile._result_limit || 10);
    $("#price-min").value = profile.min_price_clp || ""; $("#price-max").value = profile.max_price_clp < 100000000000 ? profile.max_price_clp : "";
    if (profile.max_price_uf || profile.min_price_uf) { $("#price-currency").value = "UF"; $("#price-min").value = profile.min_price_uf || ""; $("#price-max").value = profile.max_price_uf || ""; } else { $("#price-currency").value = "CLP"; }
    $$('[data-attr-min]').forEach(input => { input.value = profile.minimum_attributes?.[input.dataset.attrMin] ?? ""; });
    $$('[data-attr-max]').forEach(input => { input.value = profile.maximum_attributes?.[input.dataset.attrMax] ?? ""; });
    $("#required-features").value = (profile.required_features || []).join(", "); $("#excluded-features").value = (profile.excluded_features || []).join(", "); $("#preferred-features").value = (profile.preferred_features || []).join(", ");
  };
  const rerunHistory = async item => {
    fillFilters(item.profile); setSearchBusy(true); state.result = null;
    setProgress("Ejecutando búsqueda guardada…", "La consulta se vuelve a ejecutar sobre el catálogo local actual.", 8, "Búsqueda");
    try {
      const response = await api(`/api/history/${encodeURIComponent(item.search_id)}/run`, { method: "POST", body: "{}" });
      await pollJob(response.job_id, "Ejecutando búsqueda guardada…", async result => {
        state.result = result; state.searchId = result.search_id; state.selected.clear(); state.filterTab = "all";
        $$('[data-result-tab]').forEach(button => button.classList.toggle("active", button.dataset.resultTab === "all"));
        setQuerySummary(result.profile, profileFilters(result.profile)); renderResults(); setSearchBusy(false);
        setProgress("Búsqueda lista", "La búsqueda guardada se ejecutó con el catálogo local actual.", 100, "Listo", true); await loadHistory();
      });
    } catch (error) { setSearchBusy(false); showToast(error.message, true); }
  };
  const exportSelected = async () => {
    try {
      const response = await fetch("/api/export", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ search_id: state.searchId, listing_keys: [...state.selected] }) });
      if (!response.ok) { const data = await response.json().catch(() => ({})); throw new Error(data.detail || `Error ${response.status}`); }
      const blob = await response.blob(); const url = URL.createObjectURL(blob); const link = document.createElement("a"); link.href = url; link.download = "alternativas_procasa.csv"; document.body.append(link); link.click(); link.remove(); URL.revokeObjectURL(url);
      showToast(`${state.selected.size} propiedades exportadas a CSV.`);
    } catch (error) { showToast(`No se pudo exportar: ${error.message}`, true); }
  };
  const forceYapoSearch = async () => {
    if (!state.demandRequestId || state.awaitingConfirmation) { showToast("Confirma primero una solicitud revisada.", true); return; }
    if (!state.yapoEnabled) { showToast("Yapo se habilitará cuando el scraper pase la certificación local.", true); return; }
    try {
      $("#yapo-force-search").disabled = true;
      const response = await api(`/api/demand/${encodeURIComponent(state.demandRequestId)}/force-yapo`, { method: "POST", body: "{}" });
      await pollJob(response.job_id, "Buscando nuevamente en Yapo…", async result => {
        state.result = result; state.searchId = result.search_id; state.selected.clear(); renderResults();
        $("#yapo-force-search").disabled = false;
        setProgress("Búsqueda Yapo revisada", result.yapo_message || "Consulta local terminada.", 100, result.yapo_job?.state || "Listo", true);
        if (result.yapo_message) showToast(result.yapo_message);
      });
    } catch (error) { $("#yapo-force-search").disabled = !state.yapoEnabled || !state.demandRequestId; showToast(error.message, true); }
  };
  const searchHistoricalArchive = async () => {
    if (!state.demandRequestId || state.awaitingConfirmation) { showToast("Revisa y confirma primero una solicitud.", true); return; }
    try {
      $("#archive-search").disabled = true; setSearchBusy(true);
      setProgress("Consultando archivo histórico…", "Consulta independiente. Las fichas antiguas no se muestran como disponibles.", 12, "Archivo histórico");
      const result = await api(`/api/demand/${encodeURIComponent(state.demandRequestId)}/archive-search`, { method: "POST", body: "{}" });
      state.result = result; state.searchId = result.search_id; state.selected.clear();
      renderResults(); setSearchBusy(false); $("#archive-search").disabled = false;
      setProgress("Consulta histórica lista", `${result.review_count} fichas antiguas · requiere verificación actual`, 100, "Histórico", true);
      await loadHistory();
    } catch (error) { $("#archive-search").disabled = false; setSearchBusy(false); showToast(error.message, true); }
  };
  const refreshCatalog = async () => {
    try {
      const response = await api("/api/catalog/reload", { method: "POST", body: "{}" }); setSearchBusy(true); state.result = null;
      setProgress("Actualizando catálogo local…", "Los textos ya presentes se reutilizan desde la caché SQLite; se calculan solo los embeddings faltantes.", 7, "Catálogo");
      await pollJob(response.job_id, "Actualizando catálogo local…", async result => {
        await loadFacets(); $("#results-list").replaceChildren(); $("#results-toolbar").classList.add("hidden"); $("#result-footnote").classList.add("hidden"); $("#empty-state").classList.remove("hidden"); $("#results-title").textContent = "Tus resultados aparecerán aquí"; $("#results-subtitle").textContent = "Describe la búsqueda y aplica los filtros necesarios.";
        setSearchBusy(false); setProgress("Catálogo actualizado", `${result.rows.toLocaleString("es-CL")} fichas · caché SQLite incremental`, 100, "Listo", true); showToast("Catálogo local actualizado.");
      });
    } catch (error) { setSearchBusy(false); showToast(error.message, true); }
  };
  const syncProcasaCatalog = async () => {
    try {
      const response = await api("/api/catalog/procasa-sync", { method: "POST", body: "{}" });
      setSearchBusy(true); state.result = null;
      setProgress("Sincronizando cartera PROCASA…", "Lectura verificada de Prop360 y actualización incremental del catálogo SQLite.", 8, "MongoDB solo lectura");
      await pollJob(response.job_id, "Sincronizando cartera PROCASA…", async result => {
        const report = result.sync || {};
        await loadFacets();
        $("#results-list").replaceChildren(); $("#results-toolbar").classList.add("hidden");
        $("#result-footnote").classList.add("hidden"); $("#empty-state").classList.remove("hidden");
        $("#results-title").textContent = "Tus resultados aparecerán aquí";
        $("#results-subtitle").textContent = "Describe la búsqueda y aplica los filtros necesarios.";
        setSearchBusy(false);
        const summary = `${(report.read_count || 0).toLocaleString("es-CL")} leídas · ${(report.new_properties || 0).toLocaleString("es-CL")} nuevas · ${(report.updated_properties || 0).toLocaleString("es-CL")} actualizadas · ${(report.conflicts || 0).toLocaleString("es-CL")} conflictos`;
        setProgress("Cartera PROCASA sincronizada", summary, 100, "Listo", true);
        showToast(`Catálogo PROCASA actualizado: ${summary}.`);
      });
    } catch (error) { setSearchBusy(false); setProgress("No se pudo sincronizar PROCASA", error.message, 100, "Error"); showToast(error.message, true); }
  };
  const refreshVerification = async () => {
    try {
      setSearchBusy(true); setProgress("Actualizando vigencia…", "Lote rotativo con caché SQLite; no se contactan portales que bloquean la verificación.", 7, "Vigencia");
      const response = await api("/api/verification/refresh", { method: "POST", body: JSON.stringify({ limit: 50 }) });
      await pollJob(response.job_id, "Actualizando vigencia…", async result => {
        setSearchBusy(false); setProgress("Actualización de vigencia lista", `${result.checked} anuncios procesados en esta pasada local.`, 100, "Vigencia", true);
        showToast(`${result.checked} anuncios procesados; resultados guardados en SQLite.`); await loadVerificationSummary();
      });
    } catch (error) { setSearchBusy(false); setProgress("No se pudo actualizar", error.message, 100, "Error"); showToast(error.message, true); }
  };
  const stopApplication = async () => {
    if (!window.confirm("¿Cerrar el buscador local? Terminarán las tareas activas y tendrás que abrirlo de nuevo desde el acceso directo.")) return;
    try {
      await api("/api/shutdown", { method: "POST", body: "{}" });
      $("#stop-app").disabled = true; showToast("El buscador se está cerrando. Puedes cerrar esta pestaña.");
    } catch (error) { showToast(`No se pudo detener el servidor: ${error.message}`, true); }
  };
  const statusLoop = async () => {
    try {
      const status = await api("/api/status"); const dot = $("#status-dot"); dot.classList.toggle("ready", status.ready); dot.classList.toggle("error", status.phase === "error");
      state.yapoEnabled = Boolean(status.yapo_enabled && status.yapo_certification?.certified);
      const yapoButton = $("#yapo-force-search");
      yapoButton.disabled = !state.demandRequestId || state.awaitingConfirmation || !state.yapoEnabled;
      yapoButton.title = state.yapoEnabled ? "Buscar nuevas alternativas en Yapo" : `Yapo bloqueado hasta certificar el scraper. ${status.yapo_certification?.reason || "Habilitación local desactivada."}`;
      $("#top-status-text").textContent = status.ready ? `${status.models_loaded ? "Modelos cargados" : "Modelos pendientes"} · ${status.gpu} · ${status.rows.toLocaleString("es-CL")} fichas` : status.error ? "Error al cargar el motor" : status.message;
      if (status.ready && !state.facets) { await loadFacets(); await loadHistory(); $("#search-button").disabled = false; setProgress("Buscador listo", `${status.rows.toLocaleString("es-CL")} fichas listas para búsqueda local.`, 100, "Listo", true); }
      else if (!status.ready && status.phase === "error") { setProgress("No se pudo iniciar el buscador", status.error || status.message, 100, "Error"); }
      else if (!status.ready) setProgress("Preparando el buscador local", status.message, status.percent || 2, status.phase || "Cargando");
    } catch (error) { $("#top-status-text").textContent = "Servidor local sin respuesta"; $("#status-dot").classList.add("error"); }
    setTimeout(statusLoop, 1100);
  };

  $("#search-button").addEventListener("click", runSearch);
  $("#query").addEventListener("input", () => {
    const query = $("#query").value.trim();
    if (state.draftQuery && query !== state.draftQuery) resetCriteriaForNewQuery();
  });
  $("#query").addEventListener("keydown", event => { if (event.key === "Enter") { event.preventDefault(); runSearch(); } });
  $("#refresh-catalog").addEventListener("click", refreshCatalog); $("#reload-catalog-bottom").addEventListener("click", refreshCatalog);
  $("#sync-procasa-catalog").addEventListener("click", syncProcasaCatalog);
  $("#verification-refresh").addEventListener("click", refreshVerification);
  $("#yapo-force-search").addEventListener("click", forceYapoSearch);
  $("#archive-search").addEventListener("click", searchHistoricalArchive);
  $("#history-refresh").addEventListener("click", loadHistory); $("#export-button").addEventListener("click", exportSelected);
  $("#stop-app").addEventListener("click", stopApplication);
  $$("[data-result-tab]").forEach(button => button.addEventListener("click", () => { state.filterTab = button.dataset.resultTab; $$("[data-result-tab]").forEach(other => other.classList.toggle("active", other === button)); renderResults(); }));
  $$("[data-view]").forEach(button => button.addEventListener("click", () => { state.view = button.dataset.view; $$("[data-view]").forEach(other => other.classList.toggle("active", other === button)); renderResults(); }));
  $("#select-visible").addEventListener("click", () => { const rows = visibleResults(); const allSelected = rows.every(row => state.selected.has(row.listing_key)); rows.forEach(row => allSelected ? state.selected.delete(row.listing_key) : state.selected.add(row.listing_key)); renderResults(); });
  $("#clear-filters").addEventListener("click", () => { $("#operation").value = ""; $$("input[name='commune'],input[name='property-type']").forEach(input => { input.checked = false; }); $$('input[name="source"]').forEach(input => { input.checked = true; }); $$('[data-attr-min],[data-attr-max]').forEach(input => { input.value = ""; }); $("#price-min").value = ""; $("#price-max").value = ""; $("#required-features").value = ""; $("#excluded-features").value = ""; state.selectedSourceGroups = new Set(state.sourceOrder); renderSourcePriority(); showToast("Filtros opcionales limpiados."); });
  statusLoop();
})();
