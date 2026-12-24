/**
 * Nail Atelier — Telegram Mini App Admin Masters Module
 */
(function () {
  const AdminMastersModule = {
    async loadAdminMasters() {
      const listEl = document.getElementById("adminMastersCatalogList");
      if (!listEl) return;
      listEl.innerHTML = `<div class="slots-loading">Загружаем список мастеров...</div>`;

      try {
        const masters = await this.apiRequest("/api/admin/masters");
        this.state.admin.mastersRaw = masters;

        if (!masters || masters.length === 0) {
          listEl.innerHTML = `<div class="slots-empty">Мастера не найдены</div>`;
          return;
        }

        listEl.innerHTML = masters
          .map((m) => {
            const isActive = m.is_active;
            const rawName = (m.full_name || "").trim();
            const cleanName = escapeHtml(m.full_name);
            const cleanSpec = escapeHtml(m.specialization || "Мастер ногтевого сервиса");
            const initial = escapeHtml((rawName ? rawName[0] : "М").toUpperCase());
            const tgBadge = m.telegram_username
              ? `<span style="color:var(--accent-gold); margin-left:6px;">@${escapeHtml(m.telegram_username)}</span>`
              : "";
            const bindBadge = m.telegram_id
              ? `<span style="color:var(--accent-success); margin-left:6px;">ID: ${escapeHtml(String(m.telegram_id))}</span>`
              : `<span style="color:var(--text-muted); margin-left:6px;">не привязан</span>`;

            return `
            <div class="admin-master-card" id="m-card-${m.id}">
              <div class="avatar-letter" style="background:var(--accent-gold); color:#1c1917; width:40px; height:40px; font-size:15px; border-radius:50%; display:flex; align-items:center; justify-content:center; font-weight:700;">
                ${initial}
              </div>
              <div class="admin-master-info">
                <div class="admin-master-name">${cleanName}</div>
                <div class="admin-master-meta">${cleanSpec}</div>
                <div style="font-size:11px; color:var(--text-muted);">${escapeHtml(this.formatExperience(m.experience_years))}${tgBadge}${bindBadge}</div>
              </div>
              <div class="admin-service-controls">
                <button class="btn-action-edit" onclick="app.generateMasterInvite(${m.id}, this)" title="Одноразовая ссылка-приглашение">🔗 Инвайт</button>
                <button class="btn-action-edit" onclick="app.openMasterModalById(${m.id})">✏️ Изменить</button>
                <button class="btn-service-toggle ${isActive ? "active" : "inactive"}" onclick="app.toggleMasterActive(${m.id}, this)">
                  ${isActive ? "✓ Активен" : "✕ Отключен"}
                </button>
                <button class="btn-action-delete" onclick="app.deleteMaster(${m.id}, this)" title="Удалить мастера">🗑️</button>
              </div>
            </div>`;
          })
          .join("");
      } catch (err) {
        console.error("Admin masters load failed:", err);
        listEl.innerHTML = `<div class="slots-empty">Ошибка загрузки мастеров: ${escapeHtml(err.message)}</div>`;
      }
    },

    async deleteMaster(masterId, btnEl = null) {
      if (btnEl?.disabled) return;
      const m = (this.state.admin.mastersRaw || []).find((item) => item.id === masterId);
      const title = m ? `«${m.full_name}»` : `#${masterId}`;
      const msg = `Удалить мастера ${title} из команды студии?`;

      const doDelete = async () => {
        if (btnEl) btnEl.disabled = true;
        try {
          await this.apiRequest(`/api/admin/masters/${masterId}`, { method: "DELETE" });
          tg?.HapticFeedback?.notificationOccurred("success");
          this.showToast(`Мастер ${title} удалён`);
          await this.loadAdminMasters();
          await this.refreshMastersCatalog();
        } catch (err) {
          this.showToast("Ошибка удаления: " + err.message);
        } finally {
          if (btnEl) btnEl.disabled = false;
        }
      };

      this.confirmAction(msg, doDelete);
    },

    openMasterModal(masterObj = null) {
      tg?.HapticFeedback?.impactOccurred("light");
      this._masterModalSeq = (this._masterModalSeq || 0) + 1;
      const modal = document.getElementById("adminMasterModal");
      const titleEl = document.getElementById("adminMasterModalTitle");
      const idInput = document.getElementById("editMasterId");
      const nameInput = document.getElementById("masterFullNameInput");
      const specInput = document.getElementById("masterSpecInput");
      const expInput = document.getElementById("masterExpInput");
      const tgInput = document.getElementById("masterTelegramInput");
      const tgIdInput = document.getElementById("masterTelegramIdInput");
      const btn = document.getElementById("masterSaveBtn");

      if (!modal) return;
      if (btn) btn.disabled = false;

      if (masterObj) {
        if (titleEl) titleEl.textContent = "Редактировать мастера";
        if (idInput) idInput.value = masterObj.id;
        if (nameInput) nameInput.value = masterObj.full_name || "";
        if (specInput) specInput.value = masterObj.specialization || "";
        if (expInput) expInput.value = masterObj.experience_years ?? 3;
        if (tgInput) tgInput.value = masterObj.telegram_username ? `@${masterObj.telegram_username}` : "";
        if (tgIdInput) tgIdInput.value = masterObj.telegram_id ? String(masterObj.telegram_id) : "";
      } else {
        if (titleEl) titleEl.textContent = "Добавить мастера";
        if (idInput) idInput.value = "";
        if (nameInput) nameInput.value = "";
        if (specInput) specInput.value = "";
        if (expInput) expInput.value = 3;
        if (tgInput) tgInput.value = "";
        if (tgIdInput) tgIdInput.value = "";
      }

      modal.classList.remove("hidden");
    },

    async generateMasterInvite(masterId, btnEl = null) {
      if (btnEl?.disabled) return;
      if (btnEl) btnEl.disabled = true;
      try {
        const res = await this.apiRequest(`/api/admin/masters/${masterId}/invite`, { method: "POST" });
        const inviteTarget = res.deep_link || `/start bind_${res.token}`;
        let copied = false;
        if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
          try {
            await navigator.clipboard.writeText(inviteTarget);
            copied = true;
          } catch (_) {}
        }
        if (!copied && typeof window !== "undefined" && typeof window.prompt === "function") {
          window.prompt("Скопируйте одноразовую ссылку-приглашение (24ч):", inviteTarget);
        }
        this.showToast(copied ? `Инвайт скопирован: ${inviteTarget}` : `Инвайт (24ч): ${inviteTarget}`);
      } catch (err) {
        this.showToast("Ошибка инвайта: " + err.message);
      } finally {
        if (btnEl) btnEl.disabled = false;
      }
    },

    openMasterModalById(masterId) {
      const m = (this.state.admin.mastersRaw || []).find((item) => item.id === masterId);
      this.openMasterModal(m);
    },

    toggleMasterModal(show) {
      if (!show) {
        this._masterModalSeq = (this._masterModalSeq || 0) + 1;
      }
      const modal = document.getElementById("adminMasterModal");
      modal?.classList.toggle("hidden", !show);
    },

    async submitMasterForm() {
      const modalSeq = this._masterModalSeq || 0;
      const editId = document.getElementById("editMasterId")?.value;
      const fullName = document.getElementById("masterFullNameInput")?.value?.trim();
      const specialization = document.getElementById("masterSpecInput")?.value?.trim();
      const experienceYears = parseInt(document.getElementById("masterExpInput")?.value || "3");
      const telegramUsername = document.getElementById("masterTelegramInput")?.value?.trim();
      const rawTelegramId = document.getElementById("masterTelegramIdInput")?.value?.trim() || "";
      let telegramId = null;
      if (rawTelegramId) {
        if (!/^\d+$/.test(rawTelegramId) || parseInt(rawTelegramId, 10) <= 0) {
          this.showToast("Telegram ID должен быть положительным числом");
          return;
        }
        telegramId = parseInt(rawTelegramId, 10);
      }
      const btn = document.getElementById("masterSaveBtn");

      if (!fullName) {
        this.showToast("Укажите ФИО мастера");
        return;
      }

      if (btn) btn.disabled = true;

      try {
        if (editId) {
          await this.apiRequest(`/api/admin/masters/${editId}`, {
            method: "PUT",
            body: JSON.stringify({
              full_name: fullName,
              specialization: specialization || "",
              experience_years: experienceYears,
              telegram_username: telegramUsername || "",
              telegram_id: telegramId,
            }),
          });
          this.showToast(`Мастер «${fullName}» обновлен!`);
        } else {
          await this.apiRequest("/api/admin/masters", {
            method: "POST",
            body: JSON.stringify({
              full_name: fullName,
              specialization: specialization || "",
              experience_years: experienceYears,
              telegram_username: telegramUsername || "",
              telegram_id: telegramId,
              is_active: true,
            }),
          });
          this.showToast(`Мастер «${fullName}» добавлен!`);
        }

        tg?.HapticFeedback?.notificationOccurred("success");
        if ((this._masterModalSeq || 0) === modalSeq) {
          this.toggleMasterModal(false);
        }
        await this.loadAdminMasters();
        await this.refreshMastersCatalog();
      } catch (err) {
        this.showToast("Ошибка: " + err.message);
      } finally {
        if (btn && (this._masterModalSeq || 0) === modalSeq) {
          btn.disabled = false;
        }
      }
    },

    async toggleMasterActive(masterId, btnEl = null) {
      if (btnEl?.disabled) return;
      tg?.HapticFeedback?.impactOccurred("medium");
      if (btnEl) btnEl.disabled = true;
      const existing = (this.state.admin.mastersRaw || []).find((m) => m.id === masterId);
      const requestOpts = existing
        ? { method: "POST", body: JSON.stringify({ is_active: !existing.is_active }) }
        : { method: "POST" };
      try {
        const res = await this.apiRequest(`/api/admin/masters/${masterId}/toggle`, requestOpts);
        this.showToast(`Мастер ${res.is_active ? "активирован" : "отключен"}`);
        await this.loadAdminMasters();
        await this.refreshMastersCatalog();
      } catch (err) {
        this.showToast("Ошибка: " + err.message);
        if (!err?.status || err.status >= 500 || err.status === 409) {
          await this.loadAdminMasters().catch(() => {});
          await this.refreshMastersCatalog().catch(() => {});
        }
      } finally {
        if (btnEl) btnEl.disabled = false;
      }
    },
  };

  if (window.app) {
    Object.assign(window.app, AdminMastersModule);
  } else {
    window.addEventListener("DOMContentLoaded", () => {
      if (window.app) Object.assign(window.app, AdminMastersModule);
    });
  }
})();
