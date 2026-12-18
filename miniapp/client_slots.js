/**
 * Nail Atelier — Telegram Mini App Client Date & Slot Picker Module
 */
(function () {
  const ClientSlotsModule = {
    initDateStrip(options = {}) {
      const rawHorizon = Number(this.state.salonInfo?.booking_rules?.horizon_days);
      const horizonDays = Number.isInteger(rawHorizon) && rawHorizon >= 0 ? rawHorizon : 14;
      const todayIso = getLocalDateString();
      this._datesStripBuiltForDate = todayIso;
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

      const prevSelected = this.state.client.selectedDate;
      const canPreserve = Boolean(
        options?.preserveSelection && prevSelected && dates.some((d) => d.iso === prevSelected)
      );
      this.state.client.selectedDate = canPreserve ? prevSelected : dates[0].iso;

      if (!this.elements?.datesStrip) return;
      this.elements.datesStrip.innerHTML = dates
        .map(
          (d) => `
          <div class="date-item ${d.iso === this.state.client.selectedDate ? "active" : ""}" 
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
  };

  if (window.app) {
    Object.assign(window.app, ClientSlotsModule);
  } else {
    window.addEventListener("DOMContentLoaded", () => {
      if (window.app) Object.assign(window.app, ClientSlotsModule);
    });
  }
})();
