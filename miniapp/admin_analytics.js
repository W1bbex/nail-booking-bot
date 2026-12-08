/**
 * Nail Atelier — Telegram Mini App Admin Analytics Module
 */
(function () {
  const AdminAnalyticsModule = {
    renderAdminAnalytics() {
      const raw = this.state.admin.scheduleRaw;
      if (!raw) return;
      const stats = raw.stats || {};
      const rev = stats.revenue || 0;
      const comp = stats.completed || 0;
      const conf = stats.confirmed || 0;
      const avg = stats.avg_check || 0;

      const revEl = document.getElementById("analyticsRevenue");
      const avgEl = document.getElementById("analyticsAvgCheck");
      const compEl = document.getElementById("analyticsCompleted");
      const occEl = document.getElementById("analyticsOccupancy");

      if (revEl) revEl.textContent = `${rev.toLocaleString("ru-RU")} ₽`;
      if (avgEl) avgEl.textContent = `${avg.toLocaleString("ru-RU")} ₽`;
      if (compEl) compEl.textContent = comp;

      const rules = this.state.salonInfo?.booking_rules || {};
      const workStart = Number.isFinite(Number(rules.work_start_hour)) ? Number(rules.work_start_hour) : 10;
      const workEnd = Number.isFinite(Number(rules.work_end_hour)) ? Number(rules.work_end_hour) : 21;
      const slotsPerMaster = Math.max(1, workEnd - workStart);
      const masterCount = this.state.masters?.length || 0;
      const totalPossibleSlots = masterCount * slotsPerMaster;
      const activeBookings = comp + conf;
      const occupancy = totalPossibleSlots > 0
        ? Math.min(100, Math.round((activeBookings / totalPossibleSlots) * 100))
        : 0;
      if (occEl) occEl.textContent = `${occupancy}%`;

      const masterStatsEl = document.getElementById("adminMasterStatsList");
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
