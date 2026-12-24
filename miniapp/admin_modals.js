/**
 * Nail Atelier — Telegram Mini App Admin Modals & Booking Actions
 */
(function () {
  const AdminModalsModule = {
    toggleManualBookingModal(show) {
      tg?.HapticFeedback?.impactOccurred("light");
      const modal = document.getElementById("adminManualModal");
      if (!modal) return;

      if (show) {
        const srvSelect = document.getElementById("manualServiceSelect");
        const mSelect = document.getElementById("manualMasterSelect");
        const dInput = document.getElementById("manualDateInput");
        const tInput = document.getElementById("manualTimeInput");
        const cName = document.getElementById("manualClientName");
        const cPhone = document.getElementById("manualClientPhone");
        const comment = document.getElementById("manualComment");

        if (srvSelect && this.state.services) {
          this._manualServicesSnapshot = {};
          srvSelect.innerHTML = this.state.services
            .map((s) => {
              this._manualServicesSnapshot[String(s.id)] = {
                price: Number(s.price),
                duration_minutes: Number(s.duration_minutes),
                name: s.name,
              };
              return `<option value="${s.id}" data-price="${s.price}" data-duration="${s.duration_minutes}">${escapeHtml(s.name)} (${s.duration_minutes} мин · ${s.price} ₽)</option>`;
            })
            .join("");
        }
        if (mSelect && this.state.masters) {
          mSelect.innerHTML = this.state.masters
            .map((m) => `<option value="${m.id}">${escapeHtml(m.full_name)}</option>`)
            .join("");
        }
        if (dInput) {
          dInput.value = this.state.admin.date;
        }
        if (tInput) tInput.value = "";
        if (cName) cName.value = "";
        if (cPhone) cPhone.value = "";
        if (comment) comment.value = "";
        const submitBtn = document.getElementById("manualSubmitBtn");
        if (submitBtn) submitBtn.disabled = false;
      }

      modal.classList.toggle("hidden", !show);
    },

    async submitAdminManualBooking() {
      const btn = document.getElementById("manualSubmitBtn");
      if (btn?.disabled) return;

      const srvId = parseInt(document.getElementById("manualServiceSelect")?.value || "0", 10);
      const masterId = parseInt(document.getElementById("manualMasterSelect")?.value || "0", 10);
      const bDate = (document.getElementById("manualDateInput")?.value || "").trim();
      const bTime = (document.getElementById("manualTimeInput")?.value || "").trim();
      const cName = (document.getElementById("manualClientName")?.value || "").trim();
      const cPhone = (document.getElementById("manualClientPhone")?.value || "").trim();
      const comment = (document.getElementById("manualComment")?.value || "").trim();

      if (!srvId || !masterId || !bDate || !bTime || !cName || !cPhone) {
        this.showToast("Заполните все обязательные поля");
        return;
      }

      if (btn) btn.disabled = true;

      const serviceSnapshot =
        this._manualServicesSnapshot?.[String(srvId)] ||
        this.state.services?.find((s) => s.id === srvId) ||
        null;
      const bodyPayload = {
        service_id: srvId,
        master_id: masterId,
        date: bDate,
        start_time: bTime,
        client_name: cName,
        client_phone: cPhone,
        comment: comment || "Создано администратором через Mini App",
      };
      if (serviceSnapshot && serviceSnapshot.price !== undefined) {
        bodyPayload.expected_price = Number(serviceSnapshot.price);
      }
      if (serviceSnapshot && serviceSnapshot.duration_minutes !== undefined) {
        bodyPayload.expected_duration_minutes = Number(serviceSnapshot.duration_minutes);
      }

      try {
        await this.apiRequest("/api/admin/manual-booking", {
          method: "POST",
          body: JSON.stringify(bodyPayload),
        });

        tg?.HapticFeedback?.notificationOccurred("success");
        this.toggleManualBookingModal(false);
        this.showToast(`Клиент ${cName} успешно записан!`);
        await this.loadAdminSchedule();
      } catch (err) {
        if (err?.status === 409 && typeof this.refreshServicesCatalog === "function") {
          try {
            await this.refreshServicesCatalog();
            const srvSelect = document.getElementById("manualServiceSelect");
            if (srvSelect && Array.isArray(this.state.services)) {
              this._manualServicesSnapshot = {};
              srvSelect.innerHTML = this.state.services
                .map((s) => {
                  this._manualServicesSnapshot[String(s.id)] = {
                    price: Number(s.price),
                    duration_minutes: Number(s.duration_minutes),
                    name: s.name,
                  };
                  return `<option value="${s.id}" data-price="${s.price}" data-duration="${s.duration_minutes}">${escapeHtml(s.name)} (${s.duration_minutes} мин · ${s.price} ₽)</option>`;
                })
                .join("");
              if (this.state.services.some((s) => s.id === srvId)) {
                srvSelect.value = String(srvId);
              }
            }
          } catch (_) {}
        }
        this.showToast("Ошибка записи: " + err.message);
      } finally {
        if (btn) btn.disabled = false;
      }
    },

    async adminConfirmBooking(bookingId, btnEl = null) {
      if (btnEl?.disabled) return;
      if (btnEl) btnEl.disabled = true;
      try {
        await this.apiRequest(`/api/admin/bookings/${bookingId}/confirm`, { method: "POST" });
        tg?.HapticFeedback?.notificationOccurred("success");
        this.showToast(`Запись #${bookingId} подтверждена!`);
        await this.loadAdminSchedule();
      } catch (err) {
        this.showToast("Ошибка: " + err.message);
      } finally {
        if (btnEl) btnEl.disabled = false;
      }
    },

    async adminCancelBooking(bookingId, btnEl = null) {
      if (btnEl?.disabled) return;
      const doCancel = async () => {
        if (btnEl) btnEl.disabled = true;
        try {
          await this.apiRequest(`/api/admin/bookings/${bookingId}/cancel`, { method: "POST" });
          tg?.HapticFeedback?.notificationOccurred("warning");
          this.showToast(`Запись #${bookingId} отменена`);
          await this.loadAdminSchedule();
        } catch (err) {
          this.showToast("Ошибка: " + err.message);
        } finally {
          if (btnEl) btnEl.disabled = false;
        }
      };

      const msg = `Отменить запись #${bookingId}?`;
      this.confirmAction(msg, doCancel);
    },

    async adminCompleteBooking(bookingId, btnEl = null) {
      if (btnEl?.disabled) return;
      if (btnEl) btnEl.disabled = true;
      try {
        await this.apiRequest(`/api/admin/bookings/${bookingId}/complete`, { method: "POST" });
        tg?.HapticFeedback?.notificationOccurred("success");
        this.showToast(`Запись #${bookingId} завершена и оплачена!`);
        await this.loadAdminSchedule();
      } catch (err) {
        this.showToast("Ошибка: " + err.message);
      } finally {
        if (btnEl) btnEl.disabled = false;
      }
    },

    toggleBlockModal(show) {
      const modal = document.getElementById("blockModal");
      const errEl = document.getElementById("blockModalError");
      if (errEl) {
        errEl.textContent = "";
        errEl.classList.add("hidden");
      }
      if (show) {
        const dateInput = document.getElementById("blockDateInput");
        if (dateInput) {
          const todayIso = getLocalDateString(new Date());
          dateInput.min = todayIso;
          dateInput.value = this.state.admin.date || todayIso;
        }
        const masterSelect = document.getElementById("blockMasterSelect");
        if (masterSelect && Array.isArray(this.state.masters)) {
          const prevVal = masterSelect.value;
          masterSelect.innerHTML =
            this.state.masters.map((m) => `<option value="${m.id}">${escapeHtml(m.full_name)}</option>`).join("") +
            `<option value="0">Все мастера студии</option>`;
          if (prevVal !== undefined && prevVal !== "" && Array.from(masterSelect.options).some((o) => o.value === prevVal)) {
            masterSelect.value = prevVal;
          }
        }
      }
      if (modal) {
        modal.classList.toggle("hidden", !show);
      }
    },

    showBlockModalError(msg) {
      const errEl = document.getElementById("blockModalError");
      if (errEl) {
        errEl.textContent = msg;
        errEl.classList.remove("hidden");
      }
      this.showToast(msg);
    },

    async submitBlockInterval() {
      const masterVal = document.getElementById("blockMasterSelect")?.value;
      const masterId = parseInt(masterVal ?? "1", 10);
      const blockDate = document.getElementById("blockDateInput")?.value || this.state.admin.date;
      const startTime = document.getElementById("blockStartTime")?.value;
      const endTime = document.getElementById("blockEndTime")?.value;
      const reason = document.getElementById("blockReasonInput")?.value;

      const errEl = document.getElementById("blockModalError");
      if (errEl) {
        errEl.textContent = "";
        errEl.classList.add("hidden");
      }

      if (Number.isNaN(masterId) || !blockDate || !startTime || !endTime) {
        this.showBlockModalError("Заполните дату, мастера и время перерыва");
        return;
      }

      if (startTime >= endTime) {
        this.showBlockModalError("Время начала перерыва должно быть раньше времени окончания");
        return;
      }

      const submitBtn = document.querySelector("#blockModal button[type='submit']");
      if (submitBtn?.disabled) return;
      if (submitBtn) submitBtn.disabled = true;

      try {
        await this.apiRequest("/api/admin/block", {
          method: "POST",
          body: JSON.stringify({
            master_id: masterId,
            date: blockDate,
            start_time: startTime,
            end_time: endTime,
            reason: reason || "Технический перерыв",
          }),
        });

        tg?.HapticFeedback?.notificationOccurred("success");
        this.toggleBlockModal(false);
        this.showToast("Перерыв успешно установлен");
        if (blockDate !== this.state.admin.date) {
          this.setAdminDate(blockDate);
        } else {
          await this.loadAdminSchedule();
        }
      } catch (err) {
        this.showBlockModalError("Не удалось заблокировать: " + err.message);
      } finally {
        if (submitBtn) submitBtn.disabled = false;
      }
    },

    async adminDeleteBlock(blockId, btnEl = null, expectedDate = null, expectedToken = null) {
      if (btnEl?.disabled) return;
      if (expectedDate && this.state.admin?.date && expectedDate !== this.state.admin.date) {
        this.showToast("Список блокировок устарел для выбранной даты");
        return;
      }
      if (btnEl) btnEl.disabled = true;
      try {
        const params = new URLSearchParams();
        if (expectedDate) params.set("expected_date", expectedDate);
        if (expectedToken) params.set("expected_token", expectedToken);
        const qs = params.toString();
        const query = qs ? `?${qs}` : "";
        await this.apiRequest(`/api/admin/block/${blockId}${query}`, { method: "DELETE" });
        tg?.HapticFeedback?.notificationOccurred("success");
        this.showToast("Блокировка снята");
        await this.loadAdminSchedule();
      } catch (err) {
        this.showToast("Ошибка: " + err.message);
      } finally {
        if (btnEl) btnEl.disabled = false;
      }
    },
  };

  if (window.app) {
    Object.assign(window.app, AdminModalsModule);
  } else {
    window.addEventListener("DOMContentLoaded", () => {
      if (window.app) Object.assign(window.app, AdminModalsModule);
    });
  }
})();
