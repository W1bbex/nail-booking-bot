/**
 * Nail Atelier — Telegram Mini App Admin Studio Settings Module
 */
(function () {
  const AdminStudioModule = {
    _syncTimezoneSelect(tzInput, timezoneValue) {
      if (!tzInput) return;
      const normalized = typeof timezoneValue === "string" ? timezoneValue.trim() : "";
      if (typeof tzInput.querySelectorAll === "function") {
        tzInput.querySelectorAll('option[data-custom-tz="true"]').forEach((opt) => opt.remove?.());
      }
      const existingOpts = Array.from(tzInput.options || []);
      if (normalized && !existingOpts.some((opt) => opt.value === normalized)) {
        if (typeof document.createElement === "function" && typeof tzInput.appendChild === "function") {
          const customOpt = document.createElement("option");
          customOpt.value = normalized;
          customOpt.textContent = `${normalized} (текущий)`;
          if (typeof customOpt.setAttribute === "function") {
            customOpt.setAttribute("data-custom-tz", "true");
          }
          tzInput.appendChild(customOpt);
        }
      }
      tzInput.value = normalized || "Europe/Moscow";
    },

    loadAdminStudioSettings() {
      const salon = this.state.salonInfo?.salon || this.state.salonInfo || {};
      const nameInput = document.getElementById("studioNameInput");
      const tagInput = document.getElementById("studioTaglineInput");
      const addrInput = document.getElementById("studioAddressInput");
      const hoursInput = document.getElementById("studioHoursInput");
      const tzInput = document.getElementById("studioTimezoneInput");
      const phoneInput = document.getElementById("studioPhoneInput");
      const contactInput = document.getElementById("studioContactInput");
      const landInput = document.getElementById("studioLandmarkInput");
      const descInput = document.getElementById("studioDescInput");

      const currentTz = typeof salon.timezone === "string" ? salon.timezone.trim() : "";
      this._loadedStudioTimezone = currentTz;

      if (nameInput) nameInput.value = salon.name || "";
      if (tagInput) tagInput.value = salon.tagline || "";
      if (addrInput) addrInput.value = salon.address || "";
      if (hoursInput) hoursInput.value = salon.working_hours || "";
      this._syncTimezoneSelect(tzInput, currentTz);
      if (phoneInput) phoneInput.value = salon.phone || "";
      if (contactInput) contactInput.value = salon.contact_telegram || salon.admin_contact || "";
      if (landInput) landInput.value = salon.landmark || "";
      if (descInput) descInput.value = salon.description || "";

      const timeoutTodayInput = document.getElementById("studioTimeoutTodayInput");
      const timeoutFutureInput = document.getElementById("studioTimeoutFutureInput");
      const autoAssignInput = document.getElementById("studioAutoAssignInput");
      const workStartInput = document.getElementById("studioWorkStartInput");
      const workEndInput = document.getElementById("studioWorkEndInput");
      const rules = this.state.salonInfo?.booking_rules || {};

      if (timeoutTodayInput) timeoutTodayInput.value = salon.timeout_today_minutes ?? 10;
      if (timeoutFutureInput) timeoutFutureInput.value = salon.timeout_future_minutes ?? 30;
      if (autoAssignInput) autoAssignInput.checked = (salon.auto_assign_on_timeout !== false);
      if (workStartInput) workStartInput.value = rules.work_start_hour ?? 10;
      if (workEndInput) workEndInput.value = rules.work_end_hour ?? 21;
    },

    async submitStudioSettings() {
      const name = document.getElementById("studioNameInput")?.value?.trim();
      const tagline = document.getElementById("studioTaglineInput")?.value?.trim();
      const address = document.getElementById("studioAddressInput")?.value?.trim();
      const workingHours = document.getElementById("studioHoursInput")?.value?.trim();
      const workStartRaw = document.getElementById("studioWorkStartInput")?.value;
      const workEndRaw = document.getElementById("studioWorkEndInput")?.value;
      const workStartHour = workStartRaw !== undefined && workStartRaw !== "" ? parseInt(workStartRaw, 10) : null;
      const workEndHour = workEndRaw !== undefined && workEndRaw !== "" ? parseInt(workEndRaw, 10) : null;
      const tzSelect = document.getElementById("studioTimezoneInput");
      const selectedTimezone = typeof tzSelect?.value === "string" ? tzSelect.value.trim() : "";
      const submittedTimezone = selectedTimezone;
      const loadedTimezone = typeof this._loadedStudioTimezone === "string" ? this._loadedStudioTimezone.trim() : "";
      const phone = document.getElementById("studioPhoneInput")?.value?.trim();
      const contactTelegram = document.getElementById("studioContactInput")?.value?.trim();
      const landmark = document.getElementById("studioLandmarkInput")?.value?.trim();
      const description = document.getElementById("studioDescInput")?.value?.trim();
      const timeoutToday = parseInt(document.getElementById("studioTimeoutTodayInput")?.value ?? "10", 10) || 10;
      const timeoutFuture = parseInt(document.getElementById("studioTimeoutFutureInput")?.value ?? "30", 10) || 30;
      const autoAssign = document.getElementById("studioAutoAssignInput")?.checked ?? true;
      const btn = document.getElementById("studioSaveBtn");

      if (!name || !address || !workingHours || !phone) {
        this.showToast("Заполните обязательные поля: название, адрес, режим и телефон");
        return;
      }

      if (btn) btn.disabled = true;

      try {
        const bodyPayload = {
          name,
          tagline: tagline || "",
          address,
          working_hours: workingHours,
          phone,
          contact_telegram: contactTelegram || "",
          landmark: landmark || "",
          description: description || "",
          timeout_today_minutes: timeoutToday,
          timeout_future_minutes: timeoutFuture,
          auto_assign_on_timeout: autoAssign,
        };
        if (selectedTimezone && selectedTimezone !== loadedTimezone) {
          bodyPayload.timezone = selectedTimezone;
        }
        if (Number.isInteger(workStartHour)) bodyPayload.work_start_hour = workStartHour;
        if (Number.isInteger(workEndHour)) bodyPayload.work_end_hour = workEndHour;

        const res = await this.apiRequest("/api/admin/salon", {
          method: "PUT",
          body: JSON.stringify(bodyPayload),
        });

        tg?.HapticFeedback?.notificationOccurred("success");
        this.showToast("Настройки студии сохранены!");

        if (res.salon) {
          if (!this.state.salonInfo) this.state.salonInfo = {};
          this.state.salonInfo.salon = res.salon;
          if (typeof res.salon.timezone === "string" && res.salon.timezone.trim()) {
            const serverTz = res.salon.timezone.trim();
            this._loadedStudioTimezone = serverTz;
            const liveTzValue = typeof tzSelect?.value === "string" ? tzSelect.value.trim() : "";
            if (tzSelect && liveTzValue === submittedTimezone) {
              this._syncTimezoneSelect(tzSelect, serverTz);
            }
          }
          if (res.booking_rules) {
            this.state.salonInfo.booking_rules = res.booking_rules;
          }

          const brandTitleEl = document.getElementById("brandTitle");
          if (brandTitleEl && res.salon.tagline) brandTitleEl.textContent = res.salon.tagline;
          const addrEl = document.getElementById("aboutAddress");
          const phoneEl = document.getElementById("aboutPhone");
          const hoursEl = document.getElementById("aboutWorkingHours");
          const descEl = document.getElementById("aboutDescription");
          const contactEl = document.getElementById("aboutContact");
          if (addrEl) addrEl.textContent = res.salon.address;
          if (phoneEl) phoneEl.textContent = res.salon.phone;
          if (hoursEl) hoursEl.textContent = res.salon.working_hours;
          if (descEl) descEl.textContent = res.salon.description;
          if (contactEl) contactEl.textContent = res.salon.contact_telegram || res.salon.phone;
        }
      } catch (err) {
        this.showToast("Ошибка сохранения: " + err.message);
      } finally {
        if (btn) btn.disabled = false;
      }
    },
  };

  if (window.app) {
    Object.assign(window.app, AdminStudioModule);
  } else {
    window.addEventListener("DOMContentLoaded", () => {
      if (window.app) Object.assign(window.app, AdminStudioModule);
    });
  }
})();
