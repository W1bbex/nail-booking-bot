/**
 * Nail Atelier — Telegram Mini App Admin Navigation & Schedule Module
 */
(function () {
  const AdminModule = {
    switchAdminSubtab(subtab) {
      this.state.admin.subtab = subtab;
      tg?.HapticFeedback?.impactOccurred("light");

      document.getElementById("btnSubtabSchedule")?.classList.toggle("active", subtab === "schedule");
      document.getElementById("btnSubtabServices")?.classList.toggle("active", subtab === "services");
      document.getElementById("btnSubtabMasters")?.classList.toggle("active", subtab === "masters");
      document.getElementById("btnSubtabStudio")?.classList.toggle("active", subtab === "studio");
      document.getElementById("btnSubtabAnalytics")?.classList.toggle("active", subtab === "analytics");

      document.getElementById("adminSubtabSchedule")?.classList.toggle("hidden", subtab !== "schedule");
      document.getElementById("adminSubtabServices")?.classList.toggle("hidden", subtab !== "services");
      document.getElementById("adminSubtabMasters")?.classList.toggle("hidden", subtab !== "masters");
      document.getElementById("adminSubtabStudio")?.classList.toggle("hidden", subtab !== "studio");
      document.getElementById("adminSubtabAnalytics")?.classList.toggle("hidden", subtab !== "analytics");

      if (subtab === "services") {
        this.loadAdminServices();
      } else if (subtab === "masters") {
        this.loadAdminMasters();
      } else if (subtab === "studio") {
        this.loadAdminStudioSettings();
        this.refreshAdminStudioSettings?.(true);
      } else if (subtab === "analytics") {
        this.renderAdminAnalytics();
      } else {
        this.renderAdminBookings();
      }
    },

    async refreshAdminView() {
      tg?.HapticFeedback?.impactOccurred("medium");
      if (this.state.admin.subtab === "services") {
        await this.loadAdminServices();
      } else if (this.state.admin.subtab === "masters") {
        await this.loadAdminMasters();
      } else if (this.state.admin.subtab === "studio") {
        if (typeof this.refreshAdminStudioSettings === "function") {
          await this.refreshAdminStudioSettings(false);
        } else {
          this.loadAdminStudioSettings();
        }
      } else {
        await this.loadAdminSchedule();
      }
    },

    setAdminStatusFilter(status, pillEl) {
      this.state.admin.statusFilter = status;
      tg?.HapticFeedback?.impactOccurred("light");
      document.querySelectorAll(".admin-filter-pill").forEach((el) => el.classList.remove("active"));
      if (pillEl) pillEl.classList.add("active");
      this.renderAdminBookings();
    },

    onAdminSearch(val) {
      this.state.admin.searchQuery = (val || "").trim().toLowerCase();
      this.renderAdminBookings();
    },

    onAdminMasterFilter(val) {
      this.state.admin.masterFilter = val;
      tg?.HapticFeedback?.impactOccurred("light");
      this.renderAdminBookings();
    },

    setAdminDate(modeOrIso) {
      const todayIso = getLocalDateString();
      this._adminTodayDate = todayIso;
      let target = modeOrIso;
      const todayBtn = document.getElementById("adminDateToday");
      const tmrBtn = document.getElementById("adminDateTomorrow");
      const dateInput = document.getElementById("adminDateInput");

      todayBtn?.classList.remove("active");
      tmrBtn?.classList.remove("active");

      if (modeOrIso === "today") {
        target = todayIso;
        todayBtn?.classList.add("active");
      } else if (modeOrIso === "tomorrow") {
        target = addDaysToIsoDate(todayIso, 1).iso;
        tmrBtn?.classList.add("active");
      } else if (!target || !/^\d{4}-\d{2}-\d{2}$/.test(target)) {
        target = todayIso;
        todayBtn?.classList.add("active");
        modeOrIso = "today";
      }

      if (dateInput && target) {
        dateInput.value = target;
      }

      this.state.admin.date = target;
      const parts = target.split("-");
      const dFormatted = parts.length === 3 ? `${parts[2]}.${parts[1]}.${parts[0]}` : target;
      const dateLabel = document.getElementById("adminSelectedDateLabel");
      if (dateLabel) {
        dateLabel.textContent = (modeOrIso === "today") ? "сегодня" : (modeOrIso === "tomorrow") ? "завтра" : dFormatted;
      }
      const analyticsLabel = document.getElementById("analyticsDateLabel");
      if (analyticsLabel) {
        analyticsLabel.textContent = (modeOrIso === "today") ? "сегодня" : (modeOrIso === "tomorrow") ? "завтра" : dFormatted;
      }

      this.loadAdminSchedule();
    },

    async loadAdminSchedule() {
      if (!this.state.admin.date) {
        this.state.admin.date = getLocalDateString();
      }
      if (this._adminScheduleAbort) {
        this._adminScheduleAbort.abort();
      }
      this._adminScheduleAbort = new AbortController();
      this._adminScheduleSeq = (this._adminScheduleSeq || 0) + 1;
      const reqSeq = this._adminScheduleSeq;
      const targetDate = this.state.admin.date;

      this.state.admin.scheduleRaw = null;
      this.state.admin.scheduleStatus = "loading";
      this.state.admin.scheduleError = "";

      const kpiRevEl = document.getElementById("adminKpiRevenue");
      const kpiTotalEl = document.getElementById("adminKpiTotal");
      const kpiPendingEl = document.getElementById("adminKpiPending");
      if (kpiRevEl) kpiRevEl.textContent = "—";
      if (kpiTotalEl) kpiTotalEl.textContent = "—";
      if (kpiPendingEl) kpiPendingEl.textContent = "—";
      this.renderAdminAnalytics?.();

      const listEl = document.getElementById("adminBookingsList");
      if (listEl) listEl.innerHTML = `<div class="slots-loading">Загружаем расписание...</div>`;
      const blocksListEl = document.getElementById("adminBlocksList");
      if (blocksListEl) blocksListEl.innerHTML = `<div class="slots-loading">Загружаем блокировки...</div>`;

      try {
        const data = await this.apiRequest(`/api/admin/schedule?date=${targetDate}`, {
          signal: this._adminScheduleAbort.signal,
        });
        if (reqSeq !== this._adminScheduleSeq) return;
        this.state.admin.scheduleRaw = data;
        this.state.admin.scheduleStatus = "ready";
        this.state.admin.scheduleError = "";

        const stats = data.stats || {};
        const revLabelEl = document.getElementById("adminKpiRevenueLabel");
        const revEl = document.getElementById("adminKpiRevenue");
        const totalEl = document.getElementById("adminKpiTotal");
        const pendingEl = document.getElementById("adminKpiPending");

        const todayIso = getLocalDateString(new Date());
        const isFutureDate = this.state.admin.date > todayIso;
        if (revLabelEl) {
          revLabelEl.textContent = isFutureDate ? "Ожидаемая касса" : "Выручка дня";
        }
        if (revEl) {
          const displayRev = isFutureDate
            ? (stats.expected_revenue ?? stats.revenue ?? 0)
            : (stats.revenue || 0);
          revEl.textContent = `${displayRev.toLocaleString("ru-RU")} ₽`;
        }
        if (totalEl) totalEl.textContent = stats.total ?? (data.bookings || []).length;
        if (pendingEl) pendingEl.textContent = stats.pending ?? 0;

        const blockModal = document.getElementById("blockModal");
        const isBlockModalOpen = Boolean(blockModal && !blockModal.classList?.contains?.("hidden"));
        const masterSelect = document.getElementById("blockMasterSelect");
        if (masterSelect && Array.isArray(this.state.masters) && !isBlockModalOpen) {
          const prevBlockMaster = masterSelect.value;
          masterSelect.innerHTML =
            this.state.masters.map((m) => `<option value="${m.id}">${escapeHtml(m.full_name)}</option>`).join("") +
            `<option value="0">Все мастера студии</option>`;
          if (
            prevBlockMaster !== undefined &&
            prevBlockMaster !== "" &&
            Array.from(masterSelect.options || []).some((opt) => String(opt.value) === String(prevBlockMaster))
          ) {
            masterSelect.value = prevBlockMaster;
          }
        }
        const filterSelect = document.getElementById("adminMasterFilterSelect");
        if (filterSelect && Array.isArray(this.state.masters)) {
          const prevFilter = filterSelect.value || this.state.admin.masterFilter || "all";
          filterSelect.innerHTML = `<option value="all">Все мастера</option>` +
            this.state.masters.map((m) => `<option value="${m.id}">${escapeHtml(m.full_name)}</option>`).join("");
          const hasPrev = Array.from(filterSelect.options || []).some((opt) => opt.value === prevFilter);
          filterSelect.value = hasPrev ? prevFilter : "all";
          this.state.admin.masterFilter = filterSelect.value;
        }

        this.renderAdminBookings();
        this.renderAdminAnalytics();

        const blocksList = document.getElementById("adminBlocksList");
        if (blocksList) {
          const snapshotDate = data.date || targetDate;
          if (!data.blocked_intervals || data.blocked_intervals.length === 0) {
            blocksList.innerHTML = `
              <div class="slots-empty" style="padding:14px;">
                Нет активных блокировок на этот день
              </div>`;
          } else {
            blocksList.innerHTML = data.blocked_intervals
              .map((blk) => {
                const delArgs = blk.token
                  ? `${blk.id}, this, '${escapeHtml(snapshotDate)}', '${escapeHtml(blk.token)}'`
                  : `${blk.id}, this, '${escapeHtml(snapshotDate)}'`;
                return `
              <div class="admin-block-card" data-date="${escapeHtml(snapshotDate)}">
                <div>
                  <strong>${blk.start_time} — ${blk.end_time}</strong> · ${escapeHtml(blk.master_name)}<br>
                  <small style="color:var(--text-muted);">${escapeHtml(blk.reason || "Технический перерыв")}</small>
                </div>
                <button class="btn-danger-sm" onclick="app.adminDeleteBlock(${delArgs})">Снять</button>
              </div>
            `;
              })
              .join("");
          }
        }
      } catch (err) {
        if (err?.name === "AbortError" || reqSeq !== this._adminScheduleSeq) {
          return;
        }
        this.state.admin.scheduleRaw = null;
        this.state.admin.scheduleStatus = "error";
        this.state.admin.scheduleError = err?.message || "Не удалось загрузить расписание";
        console.error("Admin schedule load failed:", err);
        if (listEl) listEl.innerHTML = `<div class="slots-empty">Ошибка загрузки: ${escapeHtml(this.state.admin.scheduleError)}</div>`;
        const blocksList = document.getElementById("adminBlocksList");
        if (blocksList) blocksList.innerHTML = `<div class="slots-empty">Ошибка загрузки: ${escapeHtml(this.state.admin.scheduleError)}</div>`;
        this.renderAdminAnalytics?.();
      }
    },

    renderAdminBookings() {
      const listEl = document.getElementById("adminBookingsList");
      if (!listEl) return;
      const raw = this.state.admin.scheduleRaw;
      if (!raw || !raw.bookings) return;

      const allBookings = raw.bookings;
      const countAll = allBookings.length;
      const countPending = allBookings.filter((b) => b.status === "pending").length;
      const countConfirmed = allBookings.filter((b) => b.status === "confirmed").length;
      const countCompleted = allBookings.filter((b) => b.status === "completed").length;
      const countCancelled = allBookings.filter((b) => b.status.startsWith("cancelled")).length;

      const elAll = document.getElementById("statusCountAll");
      const elPend = document.getElementById("statusCountPending");
      const elConf = document.getElementById("statusCountConfirmed");
      const elComp = document.getElementById("statusCountCompleted");
      const elCanc = document.getElementById("statusCountCancelled");
      if (elAll) elAll.textContent = countAll;
      if (elPend) elPend.textContent = countPending;
      if (elConf) elConf.textContent = countConfirmed;
      if (elComp) elComp.textContent = countCompleted;
      if (elCanc) elCanc.textContent = countCancelled;

      let filtered = allBookings;
      if (this.state.admin.statusFilter === "pending") {
        filtered = filtered.filter((b) => b.status === "pending");
      } else if (this.state.admin.statusFilter === "confirmed") {
        filtered = filtered.filter((b) => b.status === "confirmed");
      } else if (this.state.admin.statusFilter === "completed") {
        filtered = filtered.filter((b) => b.status === "completed");
      } else if (this.state.admin.statusFilter === "cancelled") {
        filtered = filtered.filter((b) => b.status.startsWith("cancelled"));
      }

      if (this.state.admin.masterFilter !== "all") {
        const mid = parseInt(this.state.admin.masterFilter);
        filtered = filtered.filter((b) => b.master_id === mid);
      }

      if (this.state.admin.searchQuery) {
        const q = this.state.admin.searchQuery;
        filtered = filtered.filter((b) => {
          const nameMatch = (b.client_name || "").toLowerCase().includes(q);
          const phoneMatch = (b.client_phone || "").includes(q);
          const idMatch = `#${b.id}`.includes(q) || String(b.id) === q;
          const srvMatch = (b.service_name || "").toLowerCase().includes(q);
          return nameMatch || phoneMatch || idMatch || srvMatch;
        });
      }

      const filteredCountEl = document.getElementById("adminFilteredCount");
      if (filteredCountEl) {
        filteredCountEl.textContent = (filtered.length !== allBookings.length) ? `Найдено: ${filtered.length}` : "";
      }

      if (filtered.length === 0) {
        listEl.innerHTML = `
          <div class="slots-empty">
            ${allBookings.length === 0 ? "На эту дату записей пока нет.<br><small style='color:var(--text-muted);'>Свободные слоты открыты для записи клиентов.</small>" : "По выбранным фильтрам записей не найдено."}
          </div>`;
        return;
      }

      const statusMap = {
        pending: { label: "Ожидает", cls: "pending" },
        awaiting_client_choice: { label: "Ожидает выбора", cls: "pending" },
        confirmed: { label: "Подтверждена", cls: "confirmed" },
        completed: { label: "Завершена", cls: "completed" },
        cancelled_by_client: { label: "Отменена клиентом", cls: "cancelled_by_client" },
        cancelled_by_admin: { label: "Отменена мастером", cls: "cancelled_by_admin" },
      };

      listEl.innerHTML = filtered
        .map((b) => {
          const st = statusMap[b.status] || { label: escapeHtml(b.status), cls: "" };
          let actionsHtml = "";
          if (b.status === "pending") {
            actionsHtml = `
              <div class="admin-booking-actions">
                <button class="btn-action success" onclick="app.adminConfirmBooking(${b.id}, this)">✓ Подтвердить</button>
                <button class="btn-action danger" onclick="app.adminCancelBooking(${b.id}, this)">Отклонить</button>
              </div>`;
          } else if (b.status === "awaiting_client_choice") {
            actionsHtml = `
              <div class="admin-booking-actions">
                <button class="btn-action danger" onclick="app.adminCancelBooking(${b.id}, this)">Отменить</button>
              </div>`;
          } else if (b.status === "confirmed") {
            actionsHtml = `
              <div class="admin-booking-actions">
                <button class="btn-action complete" onclick="app.adminCompleteBooking(${b.id}, this)">✓ Завершить</button>
                <button class="btn-action danger" onclick="app.adminCancelBooking(${b.id}, this)">Отменить</button>
              </div>`;
          }

          const cleanClient = escapeHtml(b.client_name);
          const cleanPhone = escapeHtml(b.client_phone);
          const cleanService = escapeHtml(b.service_name);
          const cleanMaster = escapeHtml(b.master_name);
          const cleanComment = escapeHtml(b.comment);

          const phoneLink = cleanPhone ? `<a href="tel:${cleanPhone}" class="btn-action contact">📞 Позвонить</a>` : "";
          const tgLink = Number(b.client_telegram_id) > 0 ? `<a href="tg://user?id=${b.client_telegram_id}" class="btn-action contact" target="_blank">✈️ В Telegram</a>` : "";

          return `
            <div class="admin-booking-card">
              <div class="admin-booking-top">
                <span class="booking-badge ${st.cls}">${st.label}</span>
                <span style="font-size:12px; color:var(--text-muted); font-weight:600;">#${b.id}</span>
              </div>
              <div class="admin-booking-service">${cleanService} · ${b.service_price?.toLocaleString("ru-RU")} ₽</div>
              <div class="admin-booking-meta">
                <div>Время: <strong>${b.start_time} — ${b.end_time}</strong></div>
                <div>Мастер: <strong>${cleanMaster}</strong></div>
                <div>Клиент: <strong>${cleanClient}</strong> ${cleanPhone ? `(${cleanPhone})` : ""}</div>
                ${cleanComment ? `<div>Пожелания: <i>«${cleanComment}»</i></div>` : ""}
              </div>
              <div class="admin-booking-actions" style="margin-top:4px;">
                ${phoneLink}
                ${tgLink}
              </div>
              ${actionsHtml}
            </div>`;
        })
        .join("");
    },
  };

  if (window.app) {
    Object.assign(window.app, AdminModule);
  } else {
    window.addEventListener("DOMContentLoaded", () => {
      if (window.app) Object.assign(window.app, AdminModule);
    });
  }
})();
