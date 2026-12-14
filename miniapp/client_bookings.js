/**
 * Nail Atelier — Telegram Mini App Client Bookings List Module
 */
(function () {
  const ClientBookingsModule = {
    async loadMyBookings() {
      if (this._myBookingsAbort) {
        this._myBookingsAbort.abort();
      }
      this._myBookingsAbort = typeof AbortController !== "undefined" ? new AbortController() : null;
      this._myBookingsSeq = (this._myBookingsSeq || 0) + 1;
      const reqSeq = this._myBookingsSeq;
      this.elements.myBookingsList.innerHTML = `<div class="slots-loading">Загружаем ваши записи...</div>`;

      try {
        const fetchOpts = this._myBookingsAbort ? { signal: this._myBookingsAbort.signal } : {};
        const bookings = await this.apiRequest("/api/bookings", fetchOpts);
        if (reqSeq !== this._myBookingsSeq) {
          return;
        }
        this.state.myBookings = Array.isArray(bookings) ? bookings : [];
        if (bookings.length === 0) {
          this.elements.myBookingsList.innerHTML = `
            <div class="slots-empty">
              У вас пока нет оформленных записей.<br><br>
              <button class="btn-primary" onclick="app.showTab('book')">Записаться на маникюр</button>
            </div>`;
          return;
        }

        const statusLabels = {
          pending: "Ожидает подтверждения",
          confirmed: "Подтверждена",
          awaiting_client_choice: "Выбор другого мастера",
          cancelled_by_client: "Отменена вами",
          cancelled_by_admin: "Отменена студией",
          completed: "Завершена",
        };

        this.elements.myBookingsList.innerHTML = bookings
          .map((b) => {
            const parts = b.date.split("-");
            const dFormatted = `${parts[2]}.${parts[1]}.${parts[0]}`;
            const isActiveStatus = ["pending", "confirmed", "awaiting_client_choice"].includes(b.status);
            const isCancelable = typeof b.can_cancel === "boolean" ? b.can_cancel : isActiveStatus;
            const canReassign = b.status === "awaiting_client_choice";
            const cancelNote = !isCancelable && isActiveStatus && b.cancel_disabled_reason
              ? `<span class="booking-cancel-note" style="font-size:11px; color:var(--text-muted);">${escapeHtml(b.cancel_disabled_reason)}</span>`
              : "";

            return `
            <div class="booking-card">
              <div class="booking-card-top">
                <span class="booking-badge ${escapeHtml(b.status)}">${statusLabels[b.status] || escapeHtml(b.status)}</span>
                <span style="font-size:12px; color:var(--text-muted);">Запись #${b.id}</span>
              </div>
              <div class="booking-card-service">${escapeHtml(b.service_name)}</div>
              <div class="booking-card-details">
                <div>Мастер: <strong>${escapeHtml(b.master_name)}</strong></div>
                <div>Дата и время: <strong>${dFormatted} · ${b.start_time}—${b.end_time}</strong></div>
              </div>
              <div class="booking-card-footer">
                <span class="booking-card-price">${b.service_price.toLocaleString("ru-RU")} ₽</span>
                <div style="display:flex; gap:8px; flex-wrap:wrap; align-items:center;">
                  ${
                    canReassign
                      ? `<button class="btn-primary" onclick="app.startReassignBookingById(${b.id})">Выбрать мастера</button>`
                      : ""
                  }
                  ${
                    isCancelable
                      ? `<button class="btn-danger" onclick="app.cancelBooking(${b.id}, this)">Отменить</button>`
                      : cancelNote
                  }
                </div>
              </div>
            </div>`;
          })
          .join("");
      } catch (err) {
        if (err?.name === "AbortError" || reqSeq !== this._myBookingsSeq) {
          return;
        }
        this.elements.myBookingsList.innerHTML = `<div class="slots-empty">Ошибка загрузки: ${escapeHtml(err.message)}</div>`;
      }
    },

    startReassignBookingById(bookingId) {
      const target = Array.isArray(this.state.myBookings)
        ? this.state.myBookings.find((b) => b.id === bookingId && b.status === "awaiting_client_choice")
        : null;
      if (!target) {
        this.showToast("Заявка больше не ожидает выбора мастера");
        return;
      }
      this.startReassignBooking?.(target);
    },

    async cancelBooking(bookingId, btnEl = null) {
      if (btnEl?.disabled) return;
      const msg = `Вы действительно хотите отменить запись #${bookingId}?`;
      const doCancel = async () => {
        if (btnEl) btnEl.disabled = true;
        try {
          await this.apiRequest(`/api/bookings/${bookingId}/cancel`, { method: "POST" });
          this.showToast(`Запись #${bookingId} отменена`);
          if (this._myBookingsAbort) {
            this._myBookingsAbort.abort();
          }
          this._myBookingsSeq = (this._myBookingsSeq || 0) + 1;
          await this.loadMyBookings();
        } catch (err) {
          this.showToast("Не удалось отменить запись: " + err.message);
          if (btnEl) btnEl.disabled = false;
        }
      };

      this.confirmAction(msg, doCancel);
    },
  };

  if (window.app) {
    Object.assign(window.app, ClientBookingsModule);
  } else {
    window.addEventListener("DOMContentLoaded", () => {
      if (window.app) Object.assign(window.app, ClientBookingsModule);
    });
  }
})();
