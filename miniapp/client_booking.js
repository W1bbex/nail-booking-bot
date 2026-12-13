/**
 * Nail Atelier — Telegram Mini App Client Booking Flow Module
 */
(function () {
  const ClientBookingModule = {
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

    selectService(serviceId) {
      const s = this.state.services.find((x) => x.id === serviceId);
      if (!s) return;
      this.state.client.selectedService = s;

      // Update summary chip
      this.elements.serviceSummaryChip.innerHTML = `
        <div>
          <strong>${escapeHtml(s.name)}</strong>
          <div style="font-size:11px; color:var(--text-muted);">${s.duration_minutes} мин · ${s.price} ₽</div>
        </div>
        <button class="back-link" style="margin:0;" onclick="app.setStep(1)">Изменить</button>
      `;

      this.setStep(2);
    },

    formatExperience(years) {
      if (!years) return "Опыт от 1 года";
      const mod10 = years % 10;
      const mod100 = years % 100;
      if (mod10 === 1 && mod100 !== 11) return `Стаж: ${years} год`;
      if (mod10 >= 2 && mod10 <= 4 && (mod100 < 10 || mod100 >= 20)) return `Стаж: ${years} года`;
      return `Стаж: ${years} лет`;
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

    initDateStrip() {
      const rawHorizon = Number(this.state.salonInfo?.booking_rules?.horizon_days);
      const horizonDays = Number.isInteger(rawHorizon) && rawHorizon >= 0 ? rawHorizon : 14;
      const todayIso = getLocalDateString();
      const dates = [];

      const weekdays = ["Вс", "Пн", "Вт", "Ср", "Чт", "Пт", "Сб"];
      const months = ["янв", "фев", "мар", "апр", "май", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"];

      for (let i = 0; i <= horizonDays; i++) {
        const info = addDaysToIsoDate(todayIso, i);
        dates.push({
          iso: info.iso,
          weekday: i === 0 ? "Сег" : i === 1 ? "Зав" : weekdays[info.weekdayIndex],
          day: info.day,
          month: months[info.monthIndex],
        });
      }

      this.state.client.selectedDate = dates[0].iso;

      this.elements.datesStrip.innerHTML = dates
        .map(
          (d, idx) => `
          <div class="date-item ${idx === 0 ? "active" : ""}" 
               data-date="${d.iso}"
               onclick="app.selectDate('${d.iso}', this)">
            <span class="date-weekday">${d.weekday}</span>
            <span class="date-day">${d.day}</span>
            <span class="date-month">${d.month}</span>
          </div>`
        )
        .join("");
    },

    selectDate(isoDate, el) {
      document.querySelectorAll(".date-item").forEach((item) => item.classList.remove("active"));
      el.classList.add("active");
      this.state.client.selectedDate = isoDate;
      this.loadSlots();
    },

    async loadSlots() {
      if (!this.state.client.selectedMaster || !this.state.client.selectedService || !this.state.client.selectedDate) {
        return;
      }

      this._slotsRequestSeq = (this._slotsRequestSeq || 0) + 1;
      const reqSeq = this._slotsRequestSeq;
      const targetDate = this.state.client.selectedDate;
      if (this._slotsAbortController) {
        this._slotsAbortController.abort();
      }
      this._slotsAbortController = typeof AbortController !== "undefined" ? new AbortController() : null;

      this.elements.slotsContainer.innerHTML = `<div class="slots-loading">Загружаем свободные слоты...</div>`;

      try {
        const reassignId = this.state.client.reassignBookingId;
        const reassignParam = reassignId ? `&reassign_booking_id=${encodeURIComponent(reassignId)}` : "";
        const url = `/api/slots?master_id=${this.state.client.selectedMaster.id}&service_id=${this.state.client.selectedService.id}&date=${targetDate}&include_unavailable=true${reassignParam}`;
        const fetchOpts = this._slotsAbortController ? { signal: this._slotsAbortController.signal } : {};
        const slots = await this.apiRequest(url, fetchOpts);
        if (reqSeq !== this._slotsRequestSeq) {
          return;
        }

        const availableCount = slots.filter((s) => s.available !== false).length;
        if (slots.length === 0 || availableCount === 0) {
          const busyGrid = slots.length > 0 ? `
            <div class="slots-grid" style="margin-top:12px;">
              ${slots.map((slot) => `
                <button class="slot-btn unavailable" disabled>
                  <span>${escapeHtml(slot.start_time)}</span>
                  <span class="slot-sub">${slot.reason === "break" ? "перерыв" : "занято"}</span>
                </button>
              `).join("")}
            </div>` : "";
          this.elements.slotsContainer.innerHTML = `
            <div class="slots-empty">
              На выбранную дату нет свободных окон продолжительностью ${this.state.client.selectedService.duration_minutes} мин.<br>
              Пожалуйста, выберите другой день или мастера.
            </div>${busyGrid}`;
          return;
        }

        this.elements.slotsContainer.innerHTML = `
          <div class="slots-grid">
            ${slots
              .map((slot) => {
                if (slot.available === false) {
                  const subLabel = slot.reason === "break" ? "перерыв" : "занято";
                  return `
                    <button class="slot-btn unavailable" disabled title="Время недоступно (${subLabel})">
                      <span>${escapeHtml(slot.start_time)}</span>
                      <span class="slot-sub">${subLabel}</span>
                    </button>`;
                }
                return `
                  <button class="slot-btn" onclick="app.selectSlot('${escapeHtml(slot.start_time)}', '${escapeHtml(slot.end_time)}')">
                    <span>${escapeHtml(slot.start_time)}</span>
                  </button>`;
              })
              .join("")}
          </div>`;
      } catch (err) {
        if (err?.name === "AbortError" || reqSeq !== this._slotsRequestSeq) {
          return;
        }
        this.elements.slotsContainer.innerHTML = `<div class="slots-empty">Ошибка загрузки: ${escapeHtml(err.message)}</div>`;
      }
    },

    selectSlot(startTime, endTime) {
      this.state.client.selectedSlot = { startTime, endTime };
      this._bookingIdempotencyKey = null;
      this.setStep(4);
      this.renderReceipt();
    },

    renderReceipt() {
      const s = this.state.client.selectedService;
      const m = this.state.client.selectedMaster;
      const slot = this.state.client.selectedSlot;

      document.getElementById("receiptService").textContent = s.name;
      document.getElementById("receiptDuration").textContent = `${s.duration_minutes} мин`;
      document.getElementById("receiptMaster").textContent = m.full_name;

      const parts = this.state.client.selectedDate.split("-");
      const dFormatted = `${parts[2]}.${parts[1]}.${parts[0]}`;
      document.getElementById("receiptDateTime").textContent = `${dFormatted} в ${slot.startTime}`;
      document.getElementById("receiptPrice").textContent = `${s.price.toLocaleString("ru-RU")} ₽`;
      const submitBtn = document.getElementById("submitBtn");
      if (submitBtn && !this._isSubmittingBooking) {
        submitBtn.textContent = this.state.client.reassignBookingId
          ? "Обновить заявку"
          : "Записаться на маникюр";
      }
    },

    renderReassignBanner() {
      const bannerEl = this.elements?.reassignModeBanner || document.getElementById("reassignModeBanner");
      if (!bannerEl) return;
      const reassignId = this.state.client.reassignBookingId;
      const booking = this.state.client.reassignBooking;
      if (!reassignId) {
        bannerEl.classList.add("hidden");
        bannerEl.innerHTML = "";
        return;
      }
      const dateText = booking?.date
        ? (() => {
            const p = booking.date.split("-");
            return p.length === 3 ? `${p[2]}.${p[1]}.${p[0]}` : booking.date;
          })()
        : "";
      const timeText = booking?.start_time ? ` · ${escapeHtml(booking.start_time)}` : "";
      bannerEl.classList.remove("hidden");
      bannerEl.innerHTML = `
        <div>
          <strong>Замена мастера для заявки #${reassignId}</strong>
          <div style="font-size:11px; color:var(--text-muted);">${escapeHtml(dateText)}${timeText}</div>
        </div>
        <button class="back-link" style="margin:0;" onclick="app.clearReassignMode()">Отменить</button>
      `;
    },

    clearReassignMode() {
      const hadReassign = Boolean(this.state.client.reassignBookingId || this.state.client.reassignBooking);
      this.state.client.reassignBookingId = null;
      this.state.client.reassignBooking = null;
      const commentInput = document.getElementById("clientCommentInput");
      if (commentInput && hadReassign) {
        commentInput.value = "";
      }
      this.renderReassignBanner();
      const submitBtn = document.getElementById("submitBtn");
      if (submitBtn && !this._isSubmittingBooking) {
        submitBtn.textContent = "Записаться на маникюр";
      }
    },

    startReassignBooking(booking) {
      if (!booking || !booking.id) return;
      if (this.state.activeTab !== "book" && typeof this.showTab === "function") {
        this.showTab("book");
      } else if (this.state.client.currentStep === 5) {
        this.resetBookingFlow(false);
      }
      this.state.client.reassignBookingId = booking.id;
      this.state.client.reassignBooking = booking;
      this._bookingIdempotencyKey = null;
      this.renderReassignBanner();
      const commentInput = document.getElementById("clientCommentInput");
      if (commentInput) {
        commentInput.value = booking.comment || "";
      }
      if (booking.date && this.elements?.datesStrip) {
        const dateEl = this.elements.datesStrip.querySelector?.(`.date-item[data-date="${booking.date}"]`);
        if (dateEl) {
          document.querySelectorAll(".date-item").forEach((item) => item.classList.remove("active"));
          dateEl.classList.add("active");
          this.state.client.selectedDate = booking.date;
        }
      }
      if (booking.service_id && this.state.services?.some((s) => s.id === booking.service_id)) {
        this.selectService(booking.service_id);
      } else {
        this.setStep(1);
      }
    },

    async initReassignBookingMode(bookingId) {
      try {
        const bookings = await this.apiRequest("/api/bookings");
        if (Array.isArray(bookings)) {
          this.state.myBookings = bookings;
        }
        const target = Array.isArray(bookings)
          ? bookings.find((b) => b.id === bookingId && b.status === "awaiting_client_choice")
          : null;
        if (!target) {
          this.clearReassignMode();
          this.showToast("Заявка больше не ожидает выбора мастера");
          return false;
        }
        this.startReassignBooking(target);
        return true;
      } catch (err) {
        this.showToast("Не удалось загрузить заявку для замены: " + (err?.message || ""));
        return false;
      }
    },

    async submitBooking() {
      const name = document.getElementById("clientNameInput").value.trim();
      const phone = document.getElementById("clientPhoneInput").value.trim();
      const comment = document.getElementById("clientCommentInput").value.trim();

      if (!name || !phone) {
        this.showToast("Пожалуйста, заполните имя и телефон");
        return;
      }

      if (this._isSubmittingBooking) return;
      const submitBtn = document.getElementById("submitBtn");
      const backBtn = document.getElementById("stepConfirmBackBtn");
      this._isSubmittingBooking = true;
      if (submitBtn) {
        submitBtn.disabled = true;
        submitBtn.textContent = "Бронируем время...";
      }
      if (backBtn) backBtn.disabled = true;
      this.syncBackButton?.();
      this._bookingSubmitSeq = (this._bookingSubmitSeq || 0) + 1;
      const submitSeq = this._bookingSubmitSeq;
      const reassignBookingId = this.state.client.reassignBookingId;
      const snapshot = {
        serviceName: this.state.client.selectedService?.name || "",
        masterName: this.state.client.selectedMaster?.full_name || "",
        date: this.state.client.selectedDate || "",
        startTime: this.state.client.selectedSlot?.startTime || "",
      };

      try {
        if (!reassignBookingId && !this._bookingIdempotencyKey) {
          this._bookingIdempotencyKey =
            typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
              ? crypto.randomUUID()
              : `${Date.now()}-${Math.random().toString(36).slice(2)}`;
        }
        const payload = {
          master_id: this.state.client.selectedMaster.id,
          service_id: this.state.client.selectedService.id,
          date: snapshot.date,
          start_time: snapshot.startTime,
          client_name: name,
          client_phone: phone,
          comment: comment || null,
          expected_price: this.state.client.selectedService.price,
          expected_duration_minutes: this.state.client.selectedService.duration_minutes,
        };

        const endpoint = reassignBookingId
          ? `/api/bookings/${reassignBookingId}/reassign`
          : "/api/bookings";
        const headers = reassignBookingId
          ? {}
          : { "Idempotency-Key": this._bookingIdempotencyKey };
        const result = await this.apiRequest(endpoint, {
          method: "POST",
          headers,
          body: JSON.stringify(payload),
        });

        this._bookingIdempotencyKey = null;
        if (reassignBookingId) {
          this.clearReassignMode();
        }
        if (result.master) {
          snapshot.masterName = result.master.full_name || snapshot.masterName;
          if (this._bookingSubmitSeq === submitSeq) {
            this.state.client.selectedMaster = result.master;
          }
        }

        if (this.state.activeTab === "book") {
          this.renderSuccess(result.booking_id, snapshot);
          this.setStep(5);
        } else {
          this.resetBookingFlow(false);
          this.showToast(`Заявка #${result.booking_id} успешно создана!`);
        }
      } catch (err) {
        this.showToast("Не удалось записаться: " + err.message);
      } finally {
        this._isSubmittingBooking = false;
        if (submitBtn) {
          submitBtn.disabled = false;
          submitBtn.textContent = this.state.client.reassignBookingId
            ? "Обновить заявку"
            : "Записаться на маникюр";
        }
        if (backBtn) backBtn.disabled = false;
        this.syncBackButton?.();
      }
    },

    renderSuccess(bookingId, snapshot = null) {
      const view = snapshot || {
        serviceName: this.state.client.selectedService?.name || "",
        masterName: this.state.client.selectedMaster?.full_name || "",
        date: this.state.client.selectedDate || "",
        startTime: this.state.client.selectedSlot?.startTime || "",
      };
      const parts = (view.date || "").split("-");
      const dFormatted = parts.length === 3 ? `${parts[2]}.${parts[1]}.${parts[0]}` : view.date;

      document.getElementById("successDetails").innerHTML = `
        <div class="booking-receipt card" style="text-align:left; margin-bottom:16px;">
          <div class="receipt-row">
            <span class="receipt-label">Номер заявки:</span>
            <span class="receipt-value highlight">#${bookingId}</span>
          </div>
          <div class="receipt-row">
            <span class="receipt-label">Услуга:</span>
            <span class="receipt-value">${escapeHtml(view.serviceName)}</span>
          </div>
          <div class="receipt-row">
            <span class="receipt-label">Мастер:</span>
            <span class="receipt-value">${escapeHtml(view.masterName)}</span>
          </div>
          <div class="receipt-row">
            <span class="receipt-label">Дата и время:</span>
            <span class="receipt-value">${dFormatted} в ${view.startTime}</span>
          </div>
        </div>
      `;
    },

    setStep(stepNumber) {
      this.state.client.currentStep = stepNumber;

      // Update dots
      document.querySelectorAll(".step-dot").forEach((dot, idx) => {
        dot.classList.toggle("active", idx + 1 === stepNumber);
      });

      const stepMap = {
        1: "stepService",
        2: "stepMaster",
        3: "stepDateTime",
        4: "stepConfirm",
        5: "stepSuccess",
      };

      Object.values(stepMap).forEach((id) => {
        document.getElementById(id)?.classList.add("hidden");
      });

      document.getElementById(stepMap[stepNumber])?.classList.remove("hidden");
      window.scrollTo({ top: 0, behavior: "smooth" });

      // Manage native Telegram BackButton visibility
      if (typeof this.syncBackButton === "function") {
        this.syncBackButton();
      } else {
        const tg = window.Telegram?.WebApp;
        if (tg?.BackButton) {
          if (stepNumber > 1 && stepNumber < 5 && !this._isSubmittingBooking) {
            tg.BackButton.show();
          } else {
            tg.BackButton.hide();
          }
        }
      }
    },

    prevStep() {
      if (this._isSubmittingBooking) return;
      if (this.state.client.currentStep > 1) {
        this.setStep(this.state.client.currentStep - 1);
      }
    },

    resetBookingFlow(switchToBookTab = true) {
      this.state.client.selectedService = null;
      this.state.client.selectedMaster = null;
      this.state.client.selectedSlot = null;
      this.clearReassignMode?.();
      const commentInput = document.getElementById("clientCommentInput");
      if (commentInput) {
        commentInput.value = "";
      }
      const submitBtn = document.getElementById("submitBtn");
      if (submitBtn) {
        submitBtn.disabled = false;
        submitBtn.textContent = "Записаться на маникюр";
      }
      this.setStep(1);
      if (switchToBookTab) {
        this.showTab("book");
      }
    },
  };

  if (window.app) {
    Object.assign(window.app, ClientBookingModule);
  } else {
    window.addEventListener("DOMContentLoaded", () => {
      if (window.app) Object.assign(window.app, ClientBookingModule);
    });
  }
})();
