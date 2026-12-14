/**
 * Nail Atelier — Telegram Mini App Admin Services Catalog Module
 */
(function () {
  const AdminServicesModule = {
    async loadAdminServices() {
      const listEl = document.getElementById("adminServicesCatalogList");
      if (!listEl) return;
      listEl.innerHTML = `<div class="slots-loading">Загружаем каталог услуг...</div>`;

      try {
        const services = await this.apiRequest("/api/admin/services");
        this.state.admin.servicesRaw = services;

        if (!services || services.length === 0) {
          listEl.innerHTML = `<div class="slots-empty">Услуги не найдены</div>`;
          return;
        }

        listEl.innerHTML = services
          .map((s) => {
            const isActive = s.is_active;
            const cleanName = escapeHtml(s.name);
            const cleanCat = escapeHtml(s.category);
            const cleanDesc = s.description ? escapeHtml(s.description) : "";

            return `
            <div class="admin-service-card" id="srv-card-${s.id}">
              <div class="admin-service-info">
                <div style="display:flex; align-items:center; gap:6px;">
                  <span class="service-category-badge">${cleanCat}</span>
                  <span class="admin-service-name">${cleanName}</span>
                </div>
                ${cleanDesc ? `<div class="admin-service-desc">${cleanDesc}</div>` : ""}
                <div class="admin-service-meta">${s.duration_minutes} мин · <strong style="color:var(--accent-gold);">${s.price.toLocaleString("ru-RU")} ₽</strong></div>
              </div>
              <div class="admin-service-controls">
                <button class="btn-action-edit" onclick="app.openServiceModalById(${s.id})">✏️ Изменить</button>
                <button class="btn-service-toggle ${isActive ? "active" : "inactive"}" onclick="app.toggleServiceActive(${s.id}, this)">
                  ${isActive ? "✓ В каталоге" : "✕ Скрыта"}
                </button>
                <button class="btn-action-delete" onclick="app.deleteService(${s.id}, this)" title="Удалить услугу">🗑️</button>
              </div>
            </div>`;
          })
          .join("");
      } catch (err) {
        console.error("Admin services load failed:", err);
        listEl.innerHTML = `<div class="slots-empty">Ошибка загрузки услуг: ${escapeHtml(err.message)}</div>`;
      }
    },

    async toggleServiceActive(serviceId, btnEl = null) {
      if (btnEl?.disabled) return;
      tg?.HapticFeedback?.impactOccurred("medium");
      if (btnEl) btnEl.disabled = true;
      const existing = (this.state.admin.servicesRaw || []).find((s) => s.id === serviceId);
      const requestOpts = existing
        ? { method: "POST", body: JSON.stringify({ is_active: !existing.is_active }) }
        : { method: "POST" };
      try {
        const res = await this.apiRequest(`/api/admin/services/${serviceId}/toggle`, requestOpts);
        this.showToast(`Услуга ${res.is_active ? "активирована" : "скрыта из каталога"}`);
        await this.loadAdminServices();
        await this.refreshServicesCatalog();
      } catch (err) {
        this.showToast("Ошибка: " + err.message);
        if (!err?.status || err.status >= 500 || err.status === 409) {
          await this.loadAdminServices().catch(() => {});
          await this.refreshServicesCatalog().catch(() => {});
        }
      } finally {
        if (btnEl) btnEl.disabled = false;
      }
    },

    async deleteService(serviceId, btnEl = null) {
      if (btnEl?.disabled) return;
      const srv = (this.state.admin.servicesRaw || []).find((s) => s.id === serviceId);
      const title = srv ? `«${srv.name}»` : `#${serviceId}`;
      const msg = `Удалить услугу ${title} из каталога?`;

      const doDelete = async () => {
        if (btnEl) btnEl.disabled = true;
        try {
          await this.apiRequest(`/api/admin/services/${serviceId}`, { method: "DELETE" });
          tg?.HapticFeedback?.notificationOccurred("success");
          this.showToast(`Услуга ${title} удалена`);
          await this.loadAdminServices();
          await this.refreshServicesCatalog();
        } catch (err) {
          this.showToast("Ошибка удаления: " + err.message);
        } finally {
          if (btnEl) btnEl.disabled = false;
        }
      };

      this.confirmAction(msg, doDelete);
    },

    openServiceModal(serviceObj = null) {
      tg?.HapticFeedback?.impactOccurred("light");
      this._serviceModalSeq = (this._serviceModalSeq || 0) + 1;
      const modal = document.getElementById("adminServiceModal");
      const titleEl = document.getElementById("adminServiceModalTitle");
      const idInput = document.getElementById("editServiceId");
      const catInput = document.getElementById("serviceCatInput");
      const nameInput = document.getElementById("serviceNameInput");
      const descInput = document.getElementById("serviceDescInput");
      const durInput = document.getElementById("serviceDurationInput");
      const priceInput = document.getElementById("servicePriceInput");
      const btn = document.getElementById("serviceSaveBtn");

      if (!modal) return;
      if (btn) btn.disabled = false;

      if (serviceObj) {
        if (titleEl) titleEl.textContent = "Редактировать услугу";
        if (idInput) idInput.value = serviceObj.id;
        if (catInput) catInput.value = serviceObj.category || "Маникюр";
        if (nameInput) nameInput.value = serviceObj.name || "";
        if (descInput) descInput.value = serviceObj.description || "";
        if (durInput) durInput.value = serviceObj.duration_minutes || 60;
        if (priceInput) priceInput.value = serviceObj.price || 0;
      } else {
        if (titleEl) titleEl.textContent = "Добавить услугу";
        if (idInput) idInput.value = "";
        if (catInput) catInput.value = "Маникюр";
        if (nameInput) nameInput.value = "";
        if (descInput) descInput.value = "";
        if (durInput) durInput.value = 60;
        if (priceInput) priceInput.value = 2500;
      }

      modal.classList.remove("hidden");
    },

    openServiceModalById(serviceId) {
      const srv = (this.state.admin.servicesRaw || []).find((s) => s.id === serviceId);
      this.openServiceModal(srv);
    },

    toggleServiceModal(show) {
      if (!show) {
        this._serviceModalSeq = (this._serviceModalSeq || 0) + 1;
      }
      const modal = document.getElementById("adminServiceModal");
      modal?.classList.toggle("hidden", !show);
    },

    async submitServiceForm() {
      const modalSeq = this._serviceModalSeq || 0;
      const editId = document.getElementById("editServiceId")?.value;
      const category = document.getElementById("serviceCatInput")?.value?.trim();
      const name = document.getElementById("serviceNameInput")?.value?.trim();
      const description = document.getElementById("serviceDescInput")?.value?.trim();
      const duration = parseInt(document.getElementById("serviceDurationInput")?.value || "60");
      const price = parseFloat(document.getElementById("servicePriceInput")?.value || "0");
      const btn = document.getElementById("serviceSaveBtn");

      if (!category || !name) {
        this.showToast("Укажите категорию и название услуги");
        return;
      }
      if (!Number.isFinite(price) || price < 0) {
        this.showToast("Цена не может быть отрицательной");
        return;
      }

      if (btn) btn.disabled = true;

      try {
        if (editId) {
          await this.apiRequest(`/api/admin/services/${editId}`, {
            method: "PUT",
            body: JSON.stringify({
              category,
              name,
              description: description || null,
              clear_description: !description,
              duration_minutes: duration,
              price,
            }),
          });
          this.showToast(`Услуга «${name}» обновлена!`);
        } else {
          await this.apiRequest("/api/admin/services", {
            method: "POST",
            body: JSON.stringify({
              category,
              name,
              description: description || null,
              duration_minutes: duration,
              price,
              is_active: true,
            }),
          });
          this.showToast(`Услуга «${name}» создана!`);
        }

        tg?.HapticFeedback?.notificationOccurred("success");
        if ((this._serviceModalSeq || 0) === modalSeq) {
          this.toggleServiceModal(false);
        }
        await this.loadAdminServices();
        await this.refreshServicesCatalog();
      } catch (err) {
        this.showToast("Ошибка: " + err.message);
      } finally {
        if (btn && (this._serviceModalSeq || 0) === modalSeq) {
          btn.disabled = false;
        }
      }
    },
  };

  if (window.app) {
    Object.assign(window.app, AdminServicesModule);
  } else {
    window.addEventListener("DOMContentLoaded", () => {
      if (window.app) Object.assign(window.app, AdminServicesModule);
    });
  }
})();
