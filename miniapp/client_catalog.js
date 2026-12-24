/**
 * Nail Atelier — Telegram Mini App Client Catalog (Services & Masters) Module
 */
(function () {
  const ClientCatalogModule = {
    renderCategories() {
      this.elements.categoryFilters.innerHTML = this.state.categories
        .map(
          (cat, i) => `
          <button class="category-pill ${i === 0 ? "active" : ""}"
                  data-category="${escapeHtml(cat)}">
            ${escapeHtml(cat)}
          </button>`
        )
        .join("");
      this.elements.categoryFilters.querySelectorAll(".category-pill").forEach((btn) => {
        btn.addEventListener("click", () => {
          this.filterCategory(btn.dataset.category || "Все", btn);
        });
      });
    },

    filterCategory(category, pillEl) {
      document.querySelectorAll(".category-pill").forEach((el) => el.classList.remove("active"));
      pillEl.classList.add("active");
      this.renderServices(category);
    },

    renderServices(categoryFilter = "Все") {
      const filtered =
        categoryFilter === "Все"
          ? this.state.services
          : this.state.services.filter((s) => s.category === categoryFilter);

      if (filtered.length === 0) {
        this.elements.servicesList.innerHTML = `<div class="slots-empty">В этой категории нет активных услуг</div>`;
        return;
      }

      this.elements.servicesList.innerHTML = filtered
        .map(
          (s) => `
          <div class="service-card" onclick="app.selectService(${s.id})">
            <div class="service-top">
              <h3 class="service-name">${escapeHtml(s.name)}</h3>
              <span class="service-price">${s.price.toLocaleString("ru-RU")} ₽</span>
            </div>
            ${s.description ? `<p class="service-desc">${escapeHtml(s.description)}</p>` : ""}
            <div class="service-meta">
              <span class="badge-duration">${s.duration_minutes} мин</span>
              <span class="badge-duration" style="background:none; border:1px solid var(--border-color);">${escapeHtml(s.category || "")}</span>
            </div>
          </div>`
        )
        .join("");
    },

    _updateServiceSummaryChip(s) {
      if (!s || !this.elements?.serviceSummaryChip) return;
      this.elements.serviceSummaryChip.innerHTML = `
        <div>
          <strong>${escapeHtml(s.name)}</strong>
          <div style="font-size:11px; color:var(--text-muted);">${s.duration_minutes} мин · ${s.price} ₽</div>
        </div>
        <button class="back-link" style="margin:0;" onclick="app.setStep(1)">Изменить</button>
      `;
    },

    selectService(serviceId) {
      const s = this.state.services.find((x) => x.id === serviceId);
      if (!s) return;
      this.state.client.selectedService = s;
      this._updateServiceSummaryChip(s);
      this.setStep(2);
    },

    formatExperience(years) {
      if (years === null || years === undefined || years === "") return "Опыт от 1 года";
      const n = Number(years);
      if (!Number.isFinite(n) || n < 0) return "Опыт от 1 года";
      if (n === 0) return "Начинающий мастер";
      const mod10 = n % 10;
      const mod100 = n % 100;
      if (mod10 === 1 && mod100 !== 11) return `Стаж: ${n} год`;
      if (mod10 >= 2 && mod10 <= 4 && (mod100 < 10 || mod100 >= 20)) return `Стаж: ${n} года`;
      return `Стаж: ${n} лет`;
    },

    renderMasters() {
      const anyMasterCard = `
        <div class="master-card any-master" onclick="app.selectMaster(0)">
          <div class="master-avatar" style="background:var(--accent-gold); color:#1c1917; font-weight:700;">✦</div>
          <div class="master-info">
            <div class="master-name">Любой свободный мастер</div>
            <div class="master-spec">Ближайшее свободное окно</div>
            <div class="master-exp">Подходит, если нужно как можно быстрее</div>
          </div>
        </div>
      `;

      this.elements.mastersList.innerHTML = anyMasterCard + this.state.masters
        .map(
          (m) => `
          <div class="master-card" onclick="app.selectMaster(${m.id})">
            <div class="master-avatar">${escapeHtml((m.full_name || "М")[0])}</div>
            <div class="master-info">
              <div class="master-name">${escapeHtml(m.full_name)}</div>
              <div class="master-spec">${escapeHtml(m.specialization)}</div>
              <div class="master-exp">${escapeHtml(this.formatExperience(m.experience_years))}</div>
            </div>
          </div>`
        )
        .join("");
    },

    selectMaster(masterId) {
      if (masterId === 0) {
        this.state.client.selectedMaster = {
          id: 0,
          full_name: "Любой свободный мастер",
          specialization: "Ближайший доступный специалист",
          experience_years: 0,
        };
      } else {
        const m = this.state.masters.find((x) => x.id === masterId);
        if (!m) return;
        this.state.client.selectedMaster = m;
      }
      this.setStep(3);
      this.loadSlots();
    },
  };

  if (window.app) {
    Object.assign(window.app, ClientCatalogModule);
  } else {
    window.addEventListener("DOMContentLoaded", () => {
      if (window.app) Object.assign(window.app, ClientCatalogModule);
    });
  }
})();
