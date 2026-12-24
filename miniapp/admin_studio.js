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
      this._loadedStudioVersion = this.state.salonInfo?.version || null;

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

      const timeoutTodayVal = salon.timeout_today_minutes ?? 10;
      const timeoutFutureVal = salon.timeout_future_minutes ?? 30;
      const autoAssignVal = salon.auto_assign_on_timeout !== false;
      const workStartVal = rules.work_start_hour ?? 10;
      const workEndVal = rules.work_end_hour ?? 21;

      if (timeoutTodayInput) timeoutTodayInput.value = timeoutTodayVal;
      if (timeoutFutureInput) timeoutFutureInput.value = timeoutFutureVal;
      if (autoAssignInput) autoAssignInput.checked = autoAssignVal;
      if (workStartInput) workStartInput.value = workStartVal;
      if (workEndInput) workEndInput.value = workEndVal;

      this._loadedStudioSnapshot = {
        name: String(salon.name || "").trim(),
        tagline: String(salon.tagline || "").trim(),
        address: String(salon.address || "").trim(),
        working_hours: String(salon.working_hours || "").trim(),
        timezone: currentTz || "Europe/Moscow",
        phone: String(salon.phone || "").trim(),
        contact_telegram: String(salon.contact_telegram || salon.admin_contact || "").trim(),
        landmark: String(salon.landmark || "").trim(),
        description: String(salon.description || "").trim(),
        timeout_today_minutes: Number(timeoutTodayVal),
        timeout_future_minutes: Number(timeoutFutureVal),
        auto_assign_on_timeout: Boolean(autoAssignVal),
        work_start_hour: Number(workStartVal),
        work_end_hour: Number(workEndVal),
      };
    },

    async refreshAdminStudioSettings(silent = false) {
      const seq = (this._studioRefreshSeq || 0) + 1;
      this._studioRefreshSeq = seq;
      const beforeSnapshot = this._loadedStudioSnapshot ? { ...this._loadedStudioSnapshot } : null;
      try {
        const res = await this.apiRequest("/api/admin/salon");
        if (seq !== this._studioRefreshSeq) return;
        if (res && typeof res === "object") {
          this.state.salonInfo = {
            ...(this.state.salonInfo || {}),
            salon: res.salon || {},
            booking_rules: res.booking_rules || {},
            version: res.version || null,
          };
          const hasDirtyEdit =
            beforeSnapshot &&
            document.getElementById("studioNameInput") &&
            document.getElementById("studioNameInput").value !== String(beforeSnapshot.name || "");
          if (!hasDirtyEdit) {
            this.loadAdminStudioSettings();
          }
        }
      } catch (err) {
        if (!silent) {
          this.showToast("Ошибка обновления настроек: " + (err?.message || ""));
        }
      }
    },

    async submitStudioSettings() {
      const name = document.getElementById("studioNameInput")?.value?.trim() || "";
      const tagline = document.getElementById("studioTaglineInput")?.value?.trim() || "";
      const address = document.getElementById("studioAddressInput")?.value?.trim() || "";
      const workingHours = document.getElementById("studioHoursInput")?.value?.trim() || "";
      const workStartRaw = document.getElementById("studioWorkStartInput")?.value;
      const workEndRaw = document.getElementById("studioWorkEndInput")?.value;
      const workStartHour = workStartRaw !== undefined && workStartRaw !== "" ? parseInt(workStartRaw, 10) : null;
      const workEndHour = workEndRaw !== undefined && workEndRaw !== "" ? parseInt(workEndRaw, 10) : null;
      const tzSelect = document.getElementById("studioTimezoneInput");
      const selectedTimezone = typeof tzSelect?.value === "string" ? tzSelect.value.trim() : "";
      const submittedTimezone = selectedTimezone;
      const loadedTimezone = typeof this._loadedStudioTimezone === "string" ? this._loadedStudioTimezone.trim() : "";
      const phone = document.getElementById("studioPhoneInput")?.value?.trim() || "";
      const contactTelegram = document.getElementById("studioContactInput")?.value?.trim() || "";
      const landmark = document.getElementById("studioLandmarkInput")?.value?.trim() || "";
      const description = document.getElementById("studioDescInput")?.value?.trim() || "";
      const timeoutTodayRaw = parseInt(document.getElementById("studioTimeoutTodayInput")?.value ?? "10", 10);
      const timeoutFutureRaw = parseInt(document.getElementById("studioTimeoutFutureInput")?.value ?? "30", 10);
      const timeoutToday = Number.isInteger(timeoutTodayRaw) ? timeoutTodayRaw : 10;
      const timeoutFuture = Number.isInteger(timeoutFutureRaw) ? timeoutFutureRaw : 30;
      const autoAssign = document.getElementById("studioAutoAssignInput")?.checked ?? true;
      const btn = document.getElementById("studioSaveBtn");

      if (!name || !address || !workingHours || !phone) {
        this.showToast("Заполните обязательные поля: название, адрес, режим и телефон");
        return;
      }

      const prev = this._loadedStudioSnapshot;
      const currentValues = {
        name,
        tagline,
        address,
        working_hours: workingHours,
        phone,
        contact_telegram: contactTelegram,
        landmark,
        description,
        timeout_today_minutes: timeoutToday,
        timeout_future_minutes: timeoutFuture,
        auto_assign_on_timeout: Boolean(autoAssign),
      };
      if (Number.isInteger(workStartHour)) currentValues.work_start_hour = workStartHour;
      if (Number.isInteger(workEndHour)) currentValues.work_end_hour = workEndHour;

      const bodyPayload = {};
      if (!prev) {
        Object.assign(bodyPayload, currentValues);
      } else {
        for (const [key, val] of Object.entries(currentValues)) {
          if (prev[key] !== val) {
            bodyPayload[key] = val;
          }
        }
      }
      if (selectedTimezone && selectedTimezone !== loadedTimezone) {
        bodyPayload.timezone = selectedTimezone;
      }
      if (Object.keys(bodyPayload).length === 0) {
        this.showToast("Настройки не изменились");
        return;
      }
      if (this._loadedStudioVersion) {
        bodyPayload.expected_version = this._loadedStudioVersion;
      }

      if (btn) btn.disabled = true;

      try {
        const res = await this.apiRequest("/api/admin/salon", {
          method: "PUT",
          body: JSON.stringify(bodyPayload),
        });

        tg?.HapticFeedback?.notificationOccurred("success");
        this.showToast("Настройки студии сохранены!");

        if (res.salon) {
          if (!this.state.salonInfo) this.state.salonInfo = {};
          this.state.salonInfo.salon = {
            ...(this.state.salonInfo.salon || {}),
            ...res.salon,
          };
          if (typeof res.version === "string" && res.version) {
            this.state.salonInfo.version = res.version;
            this._loadedStudioVersion = res.version;
          }
          if (typeof res.salon.timezone === "string" && res.salon.timezone.trim()) {
            const serverTz = res.salon.timezone.trim();
            this._loadedStudioTimezone = serverTz;
            const liveTzValue = typeof tzSelect?.value === "string" ? tzSelect.value.trim() : "";
            if (tzSelect && liveTzValue === submittedTimezone) {
              this._syncTimezoneSelect(tzSelect, serverTz);
            }
          }
          if (res.booking_rules) {
            this.state.salonInfo.booking_rules = {
              ...(this.state.salonInfo.booking_rules || {}),
              ...res.booking_rules,
            };
          }
          this._loadedStudioSnapshot = {
            ...(this._loadedStudioSnapshot || {}),
            ...currentValues,
            timezone: (typeof res.salon.timezone === "string" && res.salon.timezone.trim()) || selectedTimezone || loadedTimezone,
            ...(res.booking_rules || {}),
          };

          const mergedSalon = this.state.salonInfo.salon;
          const brandTitleEl = document.getElementById("brandTitle");
          if (brandTitleEl && mergedSalon.tagline) brandTitleEl.textContent = mergedSalon.tagline;
          const addrEl = document.getElementById("aboutAddress");
          const phoneEl = document.getElementById("aboutPhone");
          const hoursEl = document.getElementById("aboutWorkingHours");
          const descEl = document.getElementById("aboutDescription");
          const contactEl = document.getElementById("aboutContact");
          if (addrEl && mergedSalon.address) addrEl.textContent = mergedSalon.address;
          if (phoneEl && mergedSalon.phone) phoneEl.textContent = mergedSalon.phone;
          if (hoursEl && mergedSalon.working_hours) hoursEl.textContent = mergedSalon.working_hours;
          if (descEl && mergedSalon.description !== undefined) descEl.textContent = mergedSalon.description || "";
          if (contactEl && (mergedSalon.contact_telegram || mergedSalon.phone)) {
            contactEl.textContent = mergedSalon.contact_telegram || mergedSalon.phone;
          }
        }
      } catch (err) {
        if (err?.status === 409) {
          this.showToast("Настройки были изменены в другой вкладке. Обновите форму и повторите сохранение.");
          await this.refreshAdminStudioSettings(true);
        } else {
          this.showToast("Ошибка сохранения: " + err.message);
        }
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
