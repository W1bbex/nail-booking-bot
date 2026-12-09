/**
 * Nail Atelier — Telegram Mini App Admin Analytics Module
 */
(function () {
  function parseTimeMinutes(value) {
    if (typeof value !== "string") return null;
    const match = /^(\d{1,2}):(\d{2})$/.exec(value.trim());
    if (!match) return null;
    const hours = Number(match[1]);
    const mins = Number(match[2]);
    if (!Number.isInteger(hours) || !Number.isInteger(mins) || hours < 0 || hours > 23 || mins < 0 || mins > 59) {
      return null;
    }
    return hours * 60 + mins;
  }

  function getBookingDurationMinutes(booking) {
    const startMins = parseTimeMinutes(booking?.start_time);
    const endMins = parseTimeMinutes(booking?.end_time);
    if (startMins !== null && endMins !== null && endMins > startMins) {
      return endMins - startMins;
    }
    const explicit = Number(booking?.service_duration);
    if (Number.isFinite(explicit) && explicit > 0) {
      return explicit;
    }
    return 60;
  }

  const AdminAnalyticsModule = {
    renderAdminAnalytics() {
      const raw = this.state.admin.scheduleRaw;
      const selectedDate = this.state.admin.date;
      const scheduleStatus = this.state.admin.scheduleStatus || "idle";
      const isDateMismatch = Boolean(selectedDate && raw && raw.date && raw.date !== selectedDate);

      const revEl = document.getElementById("analyticsRevenue");
      const avgEl = document.getElementById("analyticsAvgCheck");
      const compEl = document.getElementById("analyticsCompleted");
      const occEl = document.getElementById("analyticsOccupancy");
      const masterStatsEl = document.getElementById("adminMasterStatsList");

      if (!raw || isDateMismatch || scheduleStatus === "loading" || scheduleStatus === "error") {
        if (revEl) revEl.textContent = "—";
        if (avgEl) avgEl.textContent = "—";
        if (compEl) compEl.textContent = "—";
        if (occEl) occEl.textContent = "—";
        if (masterStatsEl) {
          if (scheduleStatus === "error") {
            const errText = this.state.admin.scheduleError || "Не удалось загрузить данные";
            masterStatsEl.innerHTML = `<div class="slots-empty">Ошибка загрузки: ${escapeHtml(errText)}</div>`;
          } else if (scheduleStatus === "loading" || isDateMismatch) {
            masterStatsEl.innerHTML = `<div class="slots-loading">Загружаем аналитику...</div>`;
          } else {
            masterStatsEl.innerHTML = `<div class="slots-empty">Нет данных за выбранную дату</div>`;
          }
        }
        return;
      }

      const stats = raw.stats || {};
      const rev = stats.revenue || 0;
      const comp = stats.completed || 0;
      const conf = stats.confirmed || 0;
      const avg = stats.avg_check || 0;

      if (revEl) revEl.textContent = `${rev.toLocaleString("ru-RU")} ₽`;
      if (avgEl) avgEl.textContent = `${avg.toLocaleString("ru-RU")} ₽`;
      if (compEl) compEl.textContent = comp;

      const rules = this.state.salonInfo?.booking_rules || {};
      const workStart = Number.isFinite(Number(rules.work_start_hour)) ? Number(rules.work_start_hour) : 10;
      const workEnd = Number.isFinite(Number(rules.work_end_hour)) ? Number(rules.work_end_hour) : 21;
      const slotsPerMaster = Math.max(1, workEnd - workStart);
      const masterCount = this.state.masters?.length || 0;
      const totalPossibleMinutes = masterCount * slotsPerMaster * 60;
      const occupiedMinutes = Array.isArray(raw.bookings)
        ? raw.bookings.reduce((sum, b) => {
            if (b && ["confirmed", "completed"].includes(b.status)) {
              return sum + getBookingDurationMinutes(b);
            }
            return sum;
          }, 0)
        : (comp + conf) * 60;
      const occupancy = totalPossibleMinutes > 0
        ? Math.min(100, Math.round((occupiedMinutes / totalPossibleMinutes) * 100))
        : 0;
      if (occEl) occEl.textContent = `${occupancy}%`;

      if (masterStatsEl) {
        const masterMap = new Map();
        (this.state.masters || []).forEach((m) => {
          masterMap.set(m.id, {
            id: m.id,
            full_name: m.full_name,
            specialization: m.specialization || "Мастер студии",
          });
        });
        (raw.bookings || []).forEach((b) => {
          if (b.master_id && !masterMap.has(b.master_id)) {
            masterMap.set(b.master_id, {
              id: b.master_id,
              full_name: b.master_name || `Мастер #${b.master_id}`,
              specialization: "Архивный / скрытый мастер",
            });
          }
        });
        masterStatsEl.innerHTML = Array.from(masterMap.values())
          .map((m) => {
            const mBookings = (raw.bookings || []).filter((b) => b.master_id === m.id && ["confirmed", "completed"].includes(b.status));
            const mRev = mBookings.reduce((sum, b) => sum + (b.service_price || 0), 0);
            return `
            <div class="master-stat-row">
              <div>
                <strong style="color:var(--text-main); font-size:13px;">${escapeHtml(m.full_name)}</strong><br>
                <small style="color:var(--text-muted);">${escapeHtml(m.specialization)}</small>
              </div>
              <div style="text-align:right;">
                <span style="font-weight:700; color:var(--accent-gold); font-size:14px;">${mRev.toLocaleString("ru-RU")} ₽</span><br>
                <small style="color:var(--text-muted);">${mBookings.length} визитов</small>
              </div>
            </div>`;
          })
          .join("");
      }
    },
  };

  if (window.app) {
    Object.assign(window.app, AdminAnalyticsModule);
  } else {
    window.addEventListener("DOMContentLoaded", () => {
      if (window.app) Object.assign(window.app, AdminAnalyticsModule);
    });
  }
})();
