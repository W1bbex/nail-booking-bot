/**
 * Nail Atelier — Telegram Mini App Client Booking Submission & Navigation Module
 */
(function () {
  const BOOKING_STATUS_META = {
    pending: {
      icon: "✓",
      title: "Заявка отправлена",
      desc: "Запись ожидает подтверждения мастера. Статус можно проверить в разделе «Мои записи».",
      label: "Ожидает подтверждения",
    },
    confirmed: {
      icon: "✓",
      title: "Запись подтверждена",
      desc: "Мастер подтвердил вашу запись. Детали доступны в разделе «Мои записи».",
      label: "Подтверждена",
    },
    awaiting_client_choice: {
      icon: "✦",
      title: "Требуется выбор мастера",
      desc: "Прежний мастер не смог принять заявку. Выберите другого мастера в разделе «Мои записи».",
      label: "Выбор другого мастера",
    },
    cancelled_by_client: {
      icon: "✕",
      title: "Запись отменена",
      desc: "Вы отменили эту запись. При необходимости оформите новую заявку.",
      label: "Отменена вами",
    },
    cancelled_by_admin: {
      icon: "✕",
      title: "Запись отменена студией",
      desc: "Администратор или мастер отменил эту запись.",
      label: "Отменена студией",
    },
    completed: {
      icon: "✓",
      title: "Визит завершён",
      desc: "Эта запись уже отмечена как завершённая.",
      label: "Завершена",
    },
  };

  const ClientBookingModule = {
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
      this._bookingSubmitSeq = (this._bookingSubmitSeq || 0) + 1;
      this._isSubmittingBooking = false;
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

    async _handleBookingSubmitConflict(err, submittedService) {
      this._bookingIdempotencyKey = null;
      let refreshedSrv = null;
      if (typeof this.refreshServicesCatalog === "function") {
        try {
          await this.refreshServicesCatalog();
          refreshedSrv = this.state.services?.find((s) => s.id === submittedService?.id) || null;
        } catch (_) {}
      }
      if (typeof this.refreshServicesCatalog === "function" && submittedService?.id && !refreshedSrv) {
        this.resetBookingFlow(false);
        this.showToast("Выбранная услуга больше недоступна. Выберите другую услугу.");
        return true;
      }
      const termsChanged = Boolean(
        refreshedSrv &&
          (Number(refreshedSrv.price) !== Number(submittedService?.price) ||
            Number(refreshedSrv.duration_minutes) !== Number(submittedService?.duration_minutes))
      );
      if (termsChanged) {
        this.state.client.selectedService = refreshedSrv;
        this._updateServiceSummaryChip(refreshedSrv);
        this.state.client.selectedSlot = null;
        this._isSubmittingBooking = false;
        this.setStep(3);
        await this.loadSlots?.();
        this.showToast(
          `Условия услуги обновились: ${refreshedSrv.duration_minutes} мин · ${refreshedSrv.price} ₽. Выберите время заново.`
        );
        return true;
      }
      if (/услуг|цен|длительн|обновите/i.test(err.message || "")) {
        this.state.client.selectedSlot = null;
        this._isSubmittingBooking = false;
        this.setStep(3);
        await this.loadSlots?.();
        this.showToast(err.message);
        return true;
      }
      return false;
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
      this._activeBookingSubmitSeq = submitSeq;
      const reassignBookingId = this.state.client.reassignBookingId;
      const submittedService = this.state.client.selectedService;
      const snapshot = {
        serviceName: submittedService?.name || "",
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
          service_id: submittedService.id,
          date: snapshot.date,
          start_time: snapshot.startTime,
          client_name: name,
          client_phone: phone,
          comment: comment || null,
          expected_price: submittedService.price,
          expected_duration_minutes: submittedService.duration_minutes,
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

        const isCurrentSubmit = this._bookingSubmitSeq === submitSeq;
        if (!isCurrentSubmit) {
          return;
        }

        this._bookingIdempotencyKey = null;
        if (reassignBookingId) {
          this.clearReassignMode();
        }
        if (result.master) {
          snapshot.masterName = result.master.full_name || snapshot.masterName;
          this.state.client.selectedMaster = result.master;
        }
        snapshot.status = result.status || null;
        snapshot.message = result.message || null;

        if (this.state.activeTab === "book") {
          this.renderSuccess(result.booking_id, snapshot);
          this.setStep(5);
        } else {
          this.resetBookingFlow(false);
          this.showToast(`Заявка #${result.booking_id} успешно создана!`);
        }
      } catch (err) {
        if (this._bookingSubmitSeq !== submitSeq) {
          return;
        }
        if (err?.status === 409 && (await this._handleBookingSubmitConflict(err, submittedService))) {
          return;
        }
        this.showToast("Не удалось записаться: " + err.message);
      } finally {
        if (this._activeBookingSubmitSeq === submitSeq) {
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
      }
    },

    renderSuccess(bookingId, snapshot = null) {
      const view = snapshot || {
        serviceName: this.state.client.selectedService?.name || "",
        masterName: this.state.client.selectedMaster?.full_name || "",
        date: this.state.client.selectedDate || "",
        startTime: this.state.client.selectedSlot?.startTime || "",
        status: null,
        message: null,
      };
      const parts = (view.date || "").split("-");
      const dFormatted = parts.length === 3 ? `${parts[2]}.${parts[1]}.${parts[0]}` : view.date;

      const meta = view.status ? BOOKING_STATUS_META[view.status] : null;
      const iconEl = document.getElementById("successIcon");
      const titleEl = document.getElementById("successTitle");
      const descEl = document.getElementById("successDesc");
      if (meta) {
        if (iconEl) iconEl.textContent = meta.icon;
        if (titleEl) titleEl.textContent = meta.title;
        if (descEl) descEl.textContent = meta.desc;
      } else {
        if (iconEl) iconEl.textContent = "✓";
        if (titleEl) titleEl.textContent = "Заявка отправлена";
        if (descEl) {
          descEl.textContent =
            "Запись ожидает подтверждения мастера. Статус можно проверить в разделе «Мои записи».";
        }
      }
      const statusRow = view.status
        ? `
          <div class="receipt-row">
            <span class="receipt-label">Статус:</span>
            <span class="receipt-value">${escapeHtml(meta?.label || view.status)}</span>
          </div>`
        : "";

      document.getElementById("successDetails").innerHTML = `
        <div class="booking-receipt card" style="text-align:left; margin-bottom:16px;">
          <div class="receipt-row">
            <span class="receipt-label">Номер заявки:</span>
            <span class="receipt-value highlight">#${bookingId}</span>
          </div>${statusRow}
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
      this._bookingSubmitSeq = (this._bookingSubmitSeq || 0) + 1;
      this._isSubmittingBooking = false;
      this._bookingIdempotencyKey = null;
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
      const backBtn = document.getElementById("stepConfirmBackBtn");
      if (backBtn) backBtn.disabled = false;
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
