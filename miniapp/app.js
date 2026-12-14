/**
 * Nail Atelier — Telegram Mini App Client Engine
 */

function escapeHtml(str) {
  if (str === null || str === undefined) return "";
  return String(str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#039;");
}

function sanitizeImageUrl(url) {
  if (!url || typeof url !== "string") return null;
  try {
    const parsed = new URL(url, window.location.origin);
    if (parsed.protocol === "https:" || parsed.protocol === "http:") {
      return parsed.href;
    }
  } catch (_) {}
  return null;
}

function getSalonTimezone() {
  const appObj = (typeof window !== "undefined" && window.app)
    ? window.app
    : (typeof globalThis !== "undefined" ? globalThis.app : null);
  const tz = appObj?.state?.salonInfo?.salon?.timezone || appObj?.state?.salonInfo?.timezone;
  return (typeof tz === "string" && tz.trim()) ? tz.trim() : "Europe/Moscow";
}

function getLocalDateString(d = new Date(), timeZone = getSalonTimezone()) {
  try {
    const parts = new Intl.DateTimeFormat("en-US", {
      timeZone,
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
    }).formatToParts(d);
    const map = {};
    for (const part of parts) {
      if (part.type === "year" || part.type === "month" || part.type === "day") {
        map[part.type] = part.value;
      }
    }
    if (map.year && map.month && map.day) {
      return `${map.year}-${map.month}-${map.day}`;
    }
  } catch (_) {}
  const year = d.getFullYear();
  const month = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return `${year}-${month}-${day}`;
}

function addDaysToIsoDate(isoDate, offsetDays) {
  const [y, m, d] = isoDate.split("-").map(Number);
  const utc = new Date(Date.UTC(y, m - 1, d + offsetDays));
  const year = utc.getUTCFullYear();
  const month = String(utc.getUTCMonth() + 1).padStart(2, "0");
  const day = String(utc.getUTCDate()).padStart(2, "0");
  return {
    iso: `${year}-${month}-${day}`,
    weekdayIndex: utc.getUTCDay(),
    day: utc.getUTCDate(),
    monthIndex: utc.getUTCMonth(),
  };
}

const tg = window.Telegram?.WebApp;
// The application may be served below a reverse-proxy path.
const miniAppPath = window.location.pathname;
const miniAppIndex = miniAppPath.lastIndexOf("/miniapp/");
const appPrefix = miniAppIndex >= 0 ? miniAppPath.slice(0, miniAppIndex) : "";
try {
  tg?.ready();
  tg?.expand();
} catch (e) {
  console.warn("Telegram WebApp initialization error:", e);
}

const app = {
  state: {
    salonInfo: null,
    currentUser: null,
    isAdmin: false,
    services: [],
    masters: [],
    categories: [],
    activeTab: "book",

    // Isolated client booking flow state
    client: {
      currentStep: 1,
      selectedService: null,
      selectedMaster: null,
      selectedDate: null,
      selectedSlot: null,
      reassignBookingId: null,
      reassignBooking: null,
    },

    // Isolated admin panel state
    admin: {
      date: null,
      subtab: "schedule",
      statusFilter: "all",
      masterFilter: "all",
      searchQuery: "",
      scheduleRaw: null,
      scheduleStatus: "idle",
      scheduleError: "",
      servicesRaw: null,
      mastersRaw: null,
    },

    // Dev mode
    isDev: false,
    devUserId: "999000101",
  },

  elements: {
    devBanner: document.getElementById("devBanner"),
    devUserSelect: document.getElementById("devUserSelect"),
    themeToggleBtn: document.getElementById("themeToggleBtn"),
    userNameLabel: document.getElementById("userNameLabel"),
    userAvatar: document.getElementById("userAvatar"),
    adminRoleBadge: document.getElementById("adminRoleBadge"),
    loadingView: document.getElementById("loadingView"),
    bookView: document.getElementById("bookView"),
    myBookingsView: document.getElementById("myBookingsView"),
    aboutView: document.getElementById("aboutView"),
    adminView: document.getElementById("adminView"),
    adminNavTab: document.getElementById("adminNavTab"),
    categoryFilters: document.getElementById("categoryFilters"),
    servicesList: document.getElementById("servicesList"),
    mastersList: document.getElementById("mastersList"),
    datesStrip: document.getElementById("datesStrip"),
    slotsContainer: document.getElementById("slotsContainer"),
    serviceSummaryChip: document.getElementById("serviceSummaryChip"),
    reassignModeBanner: document.getElementById("reassignModeBanner"),
    myBookingsList: document.getElementById("myBookingsList"),
    adminBookingsList: document.getElementById("adminBookingsList"),
    adminBlocksList: document.getElementById("adminBlocksList"),
    toast: document.getElementById("toast"),
  },

  getInitialTab() {
    const searchParams = new URLSearchParams(window.location.search);
    const tabParam = searchParams.get("tab");
    if (tabParam === "book" || tabParam === "admin" || tabParam === "my_bookings" || tabParam === "about") {
      return tabParam;
    }
    const startAppParam = searchParams.get("startapp") || searchParams.get("tgWebAppStartParam");
    if (startAppParam) return startAppParam;

    if (window.location.hash) {
      const hashStr = window.location.hash.replace(/^#/, "");
      const hashParams = new URLSearchParams(hashStr);
      const hashTab = hashParams.get("tab");
      if (hashTab) return hashTab;
      const hashStart = hashParams.get("tgWebAppStartParam");
      if (hashStart) return hashStart;
    }

    if (window.Telegram?.WebApp?.initDataUnsafe?.start_param) {
      return window.Telegram.WebApp.initDataUnsafe.start_param;
    }

    return "book";
  },

  getInitialReassignBookingId() {
    const parsePositiveInt = (raw) => {
      if (!raw || !/^\d+$/.test(String(raw))) return null;
      const num = parseInt(String(raw), 10);
      return Number.isInteger(num) && num > 0 ? num : null;
    };
    const searchParams = new URLSearchParams(window.location?.search || "");
    const direct = parsePositiveInt(searchParams.get("reassign_booking_id"));
    if (direct !== null) return direct;
    if (window.location?.hash) {
      const hashStr = window.location.hash.replace(/^#/, "");
      const hashParams = new URLSearchParams(hashStr);
      return parsePositiveInt(hashParams.get("reassign_booking_id"));
    }
    return null;
  },

  async init() {
    this.initTheme();
    this.initPhoneMask();
    this.initUserPreview();
    this.checkEnvironment();

    try {
      await this.loadInitialData();
      this.renderCategories();
      this.renderServices();
      this.renderMasters();
      this.initDateStrip();

      // Show initial tab based on parameters or permissions
      const reassignBookingId = this.getInitialReassignBookingId();
      const initialTab = reassignBookingId ? "book" : this.getInitialTab();
      if (initialTab === "admin" && (this.state.isAdmin || this.state.currentUser?.is_admin)) {
        await this.showTab("admin");
      } else if (initialTab === "my_bookings" || initialTab === "about") {
        await this.showTab(initialTab);
      } else {
        await this.showTab("book");
      }
      if (reassignBookingId) {
        await this.initReassignBookingMode?.(reassignBookingId);
      }

      // Telegram BackButton integration
      if (tg?.BackButton) {
        tg.BackButton.onClick(() => {
          if (
            this.state.activeTab === "book" &&
            this.state.client.currentStep > 1 &&
            this.state.client.currentStep < 5 &&
            !this._isSubmittingBooking
          ) {
            this.prevStep();
          } else {
            this.syncBackButton?.();
          }
        });
      }
    } catch (err) {
      console.error("Initialization failed:", err);
      this.showToast("Ошибка загрузки данных: " + err.message);
      this.elements.bookView.innerHTML = `
        <div class="slots-empty" style="margin-top: 30px;">
          Не удалось загрузить данные студии.<br>
          <small>${escapeHtml(err.message)}</small><br><br>
          <button class="btn-primary" onclick="location.reload()">Повторить попытку</button>
        </div>`;
      this.elements.bookView.classList.remove("hidden");
    } finally {
      this.elements.loadingView.classList.add("hidden");
    }
  },

  initTheme() {
    const isDark = (tg && tg.colorScheme === "dark");
    if (isDark) {
      document.body.classList.add("dark-mode");
    }

    this.elements.themeToggleBtn?.addEventListener("click", () => {
      document.body.classList.toggle("dark-mode");
    });
  },

  initPhoneMask() {
    const bindMask = (phoneInput) => {
      if (!phoneInput) return;
      phoneInput.addEventListener("input", (e) => {
        const raw = e.target.value;
        const trimmed = raw.trim();
        const isDeleting = e.inputType && e.inputType.startsWith("delete");
        let digits = raw.replace(/\D/g, "");
        if (!digits) {
          e.target.value = !isDeleting && trimmed.startsWith("+") ? "+" : "";
          return;
        }
        // Preserve any explicit international number (+1, +44, +81, +86, +380, etc.) except +7
        if (trimmed.startsWith("+") && !digits.startsWith("7")) {
          e.target.value = "+" + digits.substring(0, 15);
          return;
        }
        if (digits.startsWith("7") || (!trimmed.startsWith("+") && digits.startsWith("8"))) {
          digits = digits.substring(1);
        }
        if (isDeleting && digits.length === 0) {
          e.target.value = "";
          return;
        }
        let formatted = "+7 (" + digits.substring(0, 3);
        if (digits.length > 3 || (!isDeleting && digits.length === 3)) {
          formatted += ") " + digits.substring(3, 6);
        }
        if (digits.length > 6 || (!isDeleting && digits.length === 6)) {
          formatted += "-" + digits.substring(6, 8);
        }
        if (digits.length > 8 || (!isDeleting && digits.length === 8)) {
          formatted += "-" + digits.substring(8, 10);
        }
        e.target.value = formatted;
      });
    };

    bindMask(document.getElementById("clientPhoneInput"));
    bindMask(document.getElementById("manualClientPhone"));
  },

  initUserPreview() {
    // Instant optimistic hydration from Telegram WebApp
    const tgUser = tg?.initDataUnsafe?.user;
    if (tgUser) {
      const first = (tgUser.first_name || "").trim();
      const last = (tgUser.last_name || "").trim();
      const fullName = [first, last].filter(Boolean).join(" ") || first || "Клиент";
      if (this.elements.userNameLabel) {
        this.elements.userNameLabel.textContent = fullName;
      }
      if (this.elements.userAvatar) {
        const fallbackChar = (first || "К")[0].toUpperCase();
        const safePhotoUrl = sanitizeImageUrl(tgUser.photo_url);
        this.elements.userAvatar.textContent = "";
        if (safePhotoUrl) {
          const img = document.createElement("img");
          img.src = safePhotoUrl;
          img.alt = first;
          img.className = "avatar-img";
          img.addEventListener("error", () => {
            if (this.elements.userAvatar) {
              this.elements.userAvatar.textContent = fallbackChar;
            }
          });
          this.elements.userAvatar.appendChild(img);
        } else {
          this.elements.userAvatar.textContent = fallbackChar;
        }
      }
      const nameInput = document.getElementById("clientNameInput");
      if (nameInput && !nameInput.value) {
        nameInput.value = fullName;
      }
    }
  },

  checkEnvironment() {
    const hasInitData = Boolean(tg?.initData);
    if (!hasInitData) {
      // Browser preview mode
      this.state.isDev = true;
      this.elements.devBanner?.classList.remove("hidden");
      this.elements.devUserSelect?.addEventListener("change", (e) => {
        this.state.devUserId = e.target.value;
        this.loadUserData();
      });
    }
  },

  async apiRequest(path, options = {}) {
    const headers = {
      "Content-Type": "application/json",
      ...(options.headers || {}),
    };

    if (tg?.initData) {
      headers["X-Telegram-Init-Data"] = tg.initData;
    } else if (this.state.isDev) {
      headers["X-Dev-User-Id"] = this.state.devUserId;
    }

    const response = await fetch(`${appPrefix}${path}`, { ...options, headers });
    if (!response.ok) {
      let detail = "Ошибка сервера";
      try {
        const errJson = await response.json();
        detail = errJson.detail || detail;
        if (Array.isArray(detail)) {
          detail = detail.map((e) => e.msg || JSON.stringify(e)).join(", ");
        }
      } catch (_) {}
      const err = new Error(detail);
      err.status = response.status;
      err.detail = detail;
      throw err;
    }
    return response.json();
  },

  confirmAction(message, onConfirm) {
    const webApp = window.Telegram?.WebApp;
    const canShowNative =
      typeof webApp?.showConfirm === "function" &&
      (typeof webApp.isVersionAtLeast !== "function" || webApp.isVersionAtLeast("6.2"));
    if (canShowNative) {
      try {
        webApp.showConfirm(message, (ok) => {
          if (ok) onConfirm();
        });
        return;
      } catch (_) {
        // Fallback to browser confirm when native WebApp dialog is unsupported
      }
    }
    if (typeof confirm === "function" && confirm(message)) {
      onConfirm();
    }
  },

  async loadInitialData() {
    const [salon, services, masters] = await Promise.all([
      this.apiRequest("/api/salon"),
      this.apiRequest("/api/services"),
      this.apiRequest("/api/masters"),
    ]);

    this.state.salonInfo = salon;
    const todayIso = getLocalDateString();
    this._adminTodayDate = todayIso;
    if (!this.state.admin.date) {
      this.state.admin.date = todayIso;
    }
    const adminDateInput = document.getElementById("adminDateInput");
    if (adminDateInput && !adminDateInput.value) {
      adminDateInput.value = this.state.admin.date;
    }
    if (!salon.server?.dev_mode && !tg?.initData) {
      this.state.isDev = false;
      this.elements.devBanner?.classList.add("hidden");
    }

    // Populate salon details into "About" view and header
    if (salon) {
      const salonObj = salon.salon || salon;
      const brandTitleEl = document.getElementById("brandTitle");
      if (brandTitleEl && (salonObj.tagline || salon.tagline)) {
        brandTitleEl.textContent = salonObj.tagline || salon.tagline;
      }
      const addrEl = document.getElementById("aboutAddress");
      const phoneEl = document.getElementById("aboutPhone");
      const hoursEl = document.getElementById("aboutWorkingHours");
      const descEl = document.getElementById("aboutDescription");
      const contactEl = document.getElementById("aboutContact");
      if (addrEl && salonObj.address) addrEl.textContent = salonObj.address;
      if (phoneEl && salonObj.phone) phoneEl.textContent = salonObj.phone;
      if (hoursEl && salonObj.working_hours) hoursEl.textContent = salonObj.working_hours;
      if (descEl && salonObj.description) descEl.textContent = salonObj.description;
      if (contactEl && (salonObj.contact_telegram || salonObj.phone)) {
        contactEl.textContent = salonObj.contact_telegram || salonObj.phone;
      }
    }
    const demoEl = document.getElementById("demoNotice");
    if (demoEl) {
      if (this.state.isDev) {
        demoEl.classList.remove("hidden");
      } else {
        demoEl.classList.add("hidden");
      }
    }
    this.state.services = services;
    this.state.masters = masters;

    // Distinct categories
    const catSet = new Set(services.map((s) => s.category));
    this.state.categories = ["Все", ...Array.from(catSet)];

    await this.loadUserData();
  },

  async refreshServicesCatalog() {
    const refreshedServices = await this.apiRequest("/api/services");
    this.state.services = refreshedServices;
    const catSet = new Set(refreshedServices.map((s) => s.category));
    this.state.categories = ["Все", ...Array.from(catSet)];
    this.renderCategories?.();
    this.renderServices?.();
  },

  async refreshMastersCatalog() {
    const refreshedMasters = await this.apiRequest("/api/masters");
    this.state.masters = refreshedMasters;
    this.renderMasters?.();
  },

  async loadUserData() {
    try {
      const user = await this.apiRequest("/api/me");
      this.state.currentUser = user;
      if (this.elements.userNameLabel) {
        this.elements.userNameLabel.textContent = user.full_name || "Клиент";
      }
      if (this.elements.userAvatar && !this.elements.userAvatar.querySelector("img")) {
        const cleanName = (user.full_name || "").trim();
        const initial = cleanName ? cleanName[0].toUpperCase() : "К";
        this.elements.userAvatar.textContent = initial;
      }
      if (user.is_admin || user.role === "admin") {
        this.state.isAdmin = true;
        this.elements.adminNavTab?.classList.remove("hidden");
        this.elements.adminRoleBadge?.classList.remove("hidden");
      } else {
        this.state.isAdmin = false;
        this.elements.adminNavTab?.classList.add("hidden");
        this.elements.adminRoleBadge?.classList.add("hidden");
        if (this.state.activeTab === "admin") {
          await this.showTab("book");
        }
      }
      const phoneInput = document.getElementById("clientPhoneInput");
      if (phoneInput) {
        phoneInput.value = user.phone || "";
      }
      const nameInput = document.getElementById("clientNameInput");
      if (nameInput) {
        if (user.full_name && !user.full_name.includes("Пользователь")) {
          nameInput.value = user.full_name;
        } else if (this.state.isDev) {
          nameInput.value = "";
        }
      }
      if (this.state.activeTab === "my_bookings") {
        await this.loadMyBookings();
      }
    } catch (e) {
      console.warn("User load failed:", e);
    }
  },

  syncBackButton() {
    if (!tg?.BackButton) return;
    const shouldShow =
      this.state.activeTab === "book" &&
      this.state.client.currentStep > 1 &&
      this.state.client.currentStep < 5 &&
      !this._isSubmittingBooking;
    if (shouldShow) {
      tg.BackButton.show();
    } else {
      tg.BackButton.hide();
    }
  },

  async showTab(tabName) {
    if (tabName === "book" && this.state.client.currentStep === 5) {
      this.resetBookingFlow();
    }
    const currentTodayIso = getLocalDateString();
    if (tabName === "book" && this._datesStripBuiltForDate && currentTodayIso !== this._datesStripBuiltForDate) {
      const prevSelectedDate = this.state.client.selectedDate;
      this.initDateStrip?.({ preserveSelection: true });
      if (this.state.client.currentStep === 3 && this.state.client.selectedDate !== prevSelectedDate) {
        this.loadSlots?.();
      }
    }
    this.state.activeTab = tabName;
    this.syncBackButton();

    document.querySelectorAll(".nav-item").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.tab === tabName);
    });

    this.elements.bookView?.classList.toggle("hidden", tabName !== "book");
    this.elements.myBookingsView?.classList.toggle("hidden", tabName !== "my_bookings");
    this.elements.aboutView?.classList.toggle("hidden", tabName !== "about");
    this.elements.adminView?.classList.toggle("hidden", tabName !== "admin");

    if (tabName === "my_bookings") {
      await this.loadMyBookings();
    } else if (tabName === "admin") {
      if (this._adminTodayDate && currentTodayIso !== this._adminTodayDate && this.state.admin.date === this._adminTodayDate) {
        this.state.admin.date = currentTodayIso;
        const adminDateInputEl = document.getElementById("adminDateInput");
        if (adminDateInputEl) adminDateInputEl.value = currentTodayIso;
      }
      this._adminTodayDate = currentTodayIso;
      if (!this.state.admin.date) {
        this.state.admin.date = currentTodayIso;
      }
      const adminDateInput = document.getElementById("adminDateInput");
      if (adminDateInput && !adminDateInput.value) {
        adminDateInput.value = this.state.admin.date;
      }
      await this.loadAdminSchedule();
    }
    window.scrollTo({ top: 0, behavior: "smooth" });
  },

  showToast(message) {
    this.elements.toast.textContent = message;
    this.elements.toast.classList.remove("hidden");
    clearTimeout(this._toastTimer);
    this._toastTimer = setTimeout(() => {
      this.elements.toast.classList.add("hidden");
    }, 3200);
  },
};

window.app = app;

// Start application on DOM content loaded
document.addEventListener("DOMContentLoaded", () => {
  app.init();
});
