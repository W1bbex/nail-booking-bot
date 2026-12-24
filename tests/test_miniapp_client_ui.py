from __future__ import annotations

import re

from tests.miniapp_node_helper import MINIAPP_DIR, _run_miniapp_node


def test_miniapp_open_block_modal_preserves_all_masters_on_schedule_refresh():
    preamble = """
function makeSelect(initialValue) {
  return {
    value: initialValue,
    _html: "",
    options: [{ value: "1" }, { value: "0" }],
    set innerHTML(val) {
      this._html = val;
      this.options = [{ value: "1" }, { value: "2" }, { value: "0" }];
      this.value = "1";
    },
    get innerHTML() { return this._html; },
  };
}
const blockModal = {
  _hidden: true,
  classList: {
    contains(cls) { return cls === "hidden" ? blockModal._hidden : false; },
    add() { blockModal._hidden = true; },
    remove() { blockModal._hidden = false; },
    toggle(_c, force) { blockModal._hidden = force === undefined ? !blockModal._hidden : !force; },
  },
};
const masterSelect = makeSelect("1");
const elementsById = {
  blockModal,
  blockMasterSelect: masterSelect,
  blockDateInput: { min: "", value: "" },
  blockStartTime: { value: "13:00" },
  blockEndTime: { value: "14:00" },
  blockReasonInput: { value: "Обед" },
  blockModalError: { textContent: "", classList: { add() {}, remove() {} } },
  adminBookingsList: { innerHTML: "" },
  adminBlocksList: { innerHTML: "" },
  adminKpiRevenue: { textContent: "" },
  adminKpiTotal: { textContent: "" },
  adminKpiPending: { textContent: "" },
};
globalThis.window = {
  location: { pathname: "/miniapp/", search: "", hash: "" },
  addEventListener() {},
  Telegram: { WebApp: { ready() {}, expand() {}, initData: "" } },
};
globalThis.document = {
  getElementById(id) { return elementsById[id] || { textContent: "", classList: { add() {}, remove() {} } }; },
  querySelector() { return null; },
  querySelectorAll() { return []; },
  addEventListener() {},
};
"""
    script_body = """
(async () => {
  const sentBlocks = [];
  app.showToast = () => {};
  app.renderAdminBookings = () => {};
  app.renderAdminAnalytics = () => {};
  app.state.masters = [{ id: 1, full_name: "Анна" }, { id: 2, full_name: "Мария" }];
  app.state.admin.date = "2026-12-18";

  app.apiRequest = async (url, opts) => {
    if (url === "/api/admin/block") {
      sentBlocks.push(JSON.parse(opts.body));
      return { success: true };
    }
    return { date: "2026-12-18", stats: { revenue: 0, total: 0, pending: 0 }, bookings: [], blocked_intervals: [] };
  };

  app.toggleBlockModal(true);
  masterSelect.value = "0";
  await app.loadAdminSchedule();
  const valueAfterRefresh = masterSelect.value;
  await app.submitBlockInterval();

  console.log(JSON.stringify({ valueAfterRefresh, sentBlocks }));
})();
"""
    payload = _run_miniapp_node(preamble, script_body, modules=("admin.js", "admin_modals.js"))
    assert payload["valueAfterRefresh"] == "0"
    assert payload["sentBlocks"][0]["master_id"] == 0

def test_miniapp_load_my_bookings_aborts_and_ignores_stale_get_after_cancel():
    preamble = """
const listEl = { innerHTML: "" };
globalThis.window = {
  location: { pathname: "/miniapp/", search: "", hash: "" },
  addEventListener() {},
  Telegram: { WebApp: { ready() {}, expand() {}, initData: "" } },
};
globalThis.document = {
  getElementById() { return null; },
  querySelectorAll() { return []; },
  addEventListener() {},
};
globalThis.confirm = () => true;
"""
    script_body = """
(async () => {
  app.elements.myBookingsList = listEl;
  app.showToast = () => {};

  let getCount = 0;
  let resolveFirstGet;
  const abortedSignals = [];
  app.apiRequest = (url, opts = {}) => {
    if (url === "/api/bookings" && (!opts.method || opts.method === "GET")) {
      getCount += 1;
      if (getCount === 1) {
        opts.signal?.addEventListener?.("abort", () => abortedSignals.push(true));
        return new Promise((resolve) => { resolveFirstGet = resolve; });
      }
      return Promise.resolve([
        {
          id: 55,
          date: "2026-12-20",
          start_time: "12:00",
          end_time: "13:00",
          status: "cancelled_by_client",
          service_name: "Маникюр",
          master_name: "Анна",
          service_price: 2000,
          can_cancel: false,
        },
      ]);
    }
    if (url === "/api/bookings/55/cancel") {
      return Promise.resolve({ success: true });
    }
    return Promise.resolve([]);
  };

  const firstLoad = app.loadMyBookings();
  await app.cancelBooking(55);
  resolveFirstGet([
    {
      id: 55,
      date: "2026-12-20",
      start_time: "12:00",
      end_time: "13:00",
      status: "pending",
      service_name: "Маникюр",
      master_name: "Анна",
      service_price: 2000,
      can_cancel: true,
    },
  ]);
  await firstLoad;

  console.log(JSON.stringify({
    aborted: abortedSignals.length > 0,
    statuses: app.state.myBookings.map((b) => b.status),
    htmlHasCancelBtn: listEl.innerHTML.includes("cancelBooking(55"),
  }));
})();
"""
    payload = _run_miniapp_node(preamble, script_body, modules=("client_bookings.js",))
    assert payload["aborted"] is True
    assert payload["statuses"] == ["cancelled_by_client"]
    assert payload["htmlHasCancelBtn"] is False

def test_miniapp_client_409_refreshes_catalog_and_resets_slot_to_step3():
    preamble = """
const elementsById = {
  clientNameInput: { value: "Елена" },
  clientPhoneInput: { value: "+79991112233" },
  clientCommentInput: { value: "" },
  submitBtn: { disabled: false, textContent: "Записаться на маникюр" },
  stepConfirmBackBtn: { disabled: false },
  serviceSummaryChip: { innerHTML: "" },
  slotsContainer: { innerHTML: "" },
};
globalThis.window = {
  location: { pathname: "/miniapp/", search: "", hash: "" },
  addEventListener() {},
  scrollTo() {},
  Telegram: { WebApp: { ready() {}, expand() {}, initData: "" } },
};
globalThis.document = {
  getElementById(id) { return elementsById[id] || { classList: { add() {}, remove() {}, toggle() {} }, innerHTML: "" }; },
  querySelectorAll() { return []; },
  addEventListener() {},
};
"""
    script_body = """
(async () => {
  app.elements.serviceSummaryChip = elementsById.serviceSummaryChip;
  app.elements.slotsContainer = elementsById.slotsContainer;
  app.elements.categoryFilters = { innerHTML: "", querySelectorAll() { return []; } };
  app.elements.servicesList = { innerHTML: "" };
  app.state.activeTab = "book";
  app.state.client.currentStep = 4;
  app.state.services = [{ id: 10, category: "Маникюр", name: "Комплекс", duration_minutes: 60, price: 2000 }];
  app.state.client.selectedService = app.state.services[0];
  app.state.client.selectedMaster = { id: 1, full_name: "Анна" };
  app.state.client.selectedDate = "2026-12-21";
  app.state.client.selectedSlot = { startTime: "10:00", endTime: "11:00" };
  app._bookingIdempotencyKey = "stale-key";

  const toasts = [];
  app.showToast = (m) => toasts.push(m);
  app.apiRequest = async (url) => {
    if (url === "/api/bookings") {
      const err = new Error("Длительность услуги изменилась");
      err.status = 409;
      throw err;
    }
    if (url === "/api/services") {
      return [{ id: 10, category: "Маникюр", name: "Комплекс", duration_minutes: 90, price: 2600 }];
    }
    if (url.startsWith("/api/slots")) {
      return [{ start_time: "12:00", end_time: "13:30", available: true }];
    }
    return [];
  };

  await app.submitBooking();
  console.log(JSON.stringify({
    step: app.state.client.currentStep,
    slot: app.state.client.selectedSlot,
    idemKey: app._bookingIdempotencyKey,
    serviceDuration: app.state.client.selectedService.duration_minutes,
    servicePrice: app.state.client.selectedService.price,
    chipHtml: elementsById.serviceSummaryChip.innerHTML,
    toasts,
  }));
})();
"""
    payload = _run_miniapp_node(preamble, script_body, modules=("client_booking.js",))
    assert payload["step"] == 3
    assert payload["slot"] is None
    assert payload["idemKey"] is None
    assert payload["serviceDuration"] == 90
    assert payload["servicePrice"] == 2600
    assert "90 мин" in payload["chipHtml"]
    assert any("90 мин" in t for t in payload["toasts"])

def test_miniapp_studio_refresh_and_dirty_only_phone_update_with_version():
    preamble = """
const tzSelect = {
  value: "Europe/Moscow",
  options: [{ value: "Europe/Moscow" }],
  querySelectorAll() { return []; },
  appendChild(opt) { this.options.push(opt); },
};
const elementsById = {
  studioNameInput: { value: "" },
  studioTaglineInput: { value: "" },
  studioAddressInput: { value: "" },
  studioHoursInput: { value: "" },
  studioTimezoneInput: tzSelect,
  studioPhoneInput: { value: "" },
  studioContactInput: { value: "" },
  studioLandmarkInput: { value: "" },
  studioDescInput: { value: "" },
  studioTimeoutTodayInput: { value: "" },
  studioTimeoutFutureInput: { value: "" },
  studioAutoAssignInput: { checked: true },
  studioWorkStartInput: { value: "" },
  studioWorkEndInput: { value: "" },
  studioSaveBtn: { disabled: false },
};
globalThis.window = {
  location: { pathname: "/miniapp/", search: "", hash: "" },
  addEventListener() {},
  Telegram: { WebApp: { ready() {}, expand() {}, initData: "" } },
};
globalThis.document = {
  getElementById(id) { return elementsById[id] || { textContent: "" }; },
  querySelectorAll() { return []; },
  createElement() { return { value: "", textContent: "", setAttribute() {} }; },
  addEventListener() {},
};
"""
    script_body = """
(async () => {
  const requests = [];
  app.showToast = () => {};
  app.apiRequest = async (url, opts = {}) => {
    requests.push({ url, method: opts.method || "GET", body: opts.body ? JSON.parse(opts.body) : null });
    if (url === "/api/admin/salon" && (!opts.method || opts.method === "GET")) {
      return {
        salon: { name: "Atelier", address: "ул. Мира 1", working_hours: "12:00 - 16:00", phone: "+79990000000", timezone: "Europe/Moscow" },
        booking_rules: { work_start_hour: 12, work_end_hour: 16 },
        version: "ver-2",
      };
    }
    return {
      success: true,
      salon: { name: "Atelier", address: "ул. Мира 1", working_hours: "12:00 - 16:00", phone: "+79991112233", timezone: "Europe/Moscow" },
      booking_rules: { work_start_hour: 12, work_end_hour: 16 },
      version: "ver-3",
    };
  };

  app.state.admin.subtab = "studio";
  app.state.salonInfo = {
    salon: { name: "Atelier", address: "ул. Мира 1", working_hours: "10:00 - 21:00", phone: "+79990000000", timezone: "Europe/Moscow" },
    booking_rules: { work_start_hour: 10, work_end_hour: 21 },
    version: "ver-1",
  };
  await app.refreshAdminView();
  const hoursAfterRefresh = elementsById.studioWorkStartInput.value + "-" + elementsById.studioWorkEndInput.value;

  elementsById.studioPhoneInput.value = "+79991112233";
  await app.submitStudioSettings();

  console.log(JSON.stringify({ hoursAfterRefresh, requests }));
})();
"""
    payload = _run_miniapp_node(preamble, script_body, modules=("admin.js", "admin_studio.js"))
    assert payload["hoursAfterRefresh"] == "12-16"
    assert payload["requests"][0] == {"url": "/api/admin/salon", "method": "GET", "body": None}
    put_body = payload["requests"][1]["body"]
    assert put_body == {"phone": "+79991112233", "expected_version": "ver-2"}

def test_miniapp_manual_booking_sends_expected_offer_and_refreshes_on_409():
    preamble = """
const modalEl = { classList: { _hidden: true, toggle(_c, force) { this._hidden = force === undefined ? !this._hidden : Boolean(force); } } };
const elementsById = {
  adminManualModal: modalEl,
  manualServiceSelect: { value: "5", innerHTML: "" },
  manualMasterSelect: { value: "2", innerHTML: "" },
  manualDateInput: { value: "2026-12-22" },
  manualTimeInput: { value: "14:00" },
  manualClientName: { value: "Ксения" },
  manualClientPhone: { value: "+79997778899" },
  manualComment: { value: "" },
  manualSubmitBtn: { disabled: false },
};
globalThis.window = {
  location: { pathname: "/miniapp/", search: "", hash: "" },
  addEventListener() {},
  Telegram: { WebApp: { ready() {}, expand() {}, initData: "" } },
};
globalThis.document = {
  getElementById(id) { return elementsById[id] || null; },
  querySelectorAll() { return []; },
  addEventListener() {},
};
"""
    script_body = """
(async () => {
  app.elements.categoryFilters = { innerHTML: "", querySelectorAll() { return []; } };
  app.elements.servicesList = { innerHTML: "" };
  app.state.services = [{ id: 5, category: "Маникюр", name: "Френч", duration_minutes: 60, price: 2400 }];
  app.state.masters = [{ id: 2, full_name: "Мария" }];
  app.state.admin.date = "2026-12-22";
  app.showToast = () => {};
  const sentBodies = [];

  app.apiRequest = async (url, opts = {}) => {
    if (url === "/api/admin/manual-booking") {
      sentBodies.push(JSON.parse(opts.body));
      const err = new Error("Стоимость услуги изменилась");
      err.status = 409;
      throw err;
    }
    if (url === "/api/services") {
      return [{ id: 5, category: "Маникюр", name: "Френч", duration_minutes: 90, price: 3200 }];
    }
    return [];
  };

  app.toggleManualBookingModal(true);
  elementsById.manualServiceSelect.value = "5";
  elementsById.manualMasterSelect.value = "2";
  elementsById.manualDateInput.value = "2026-12-22";
  elementsById.manualTimeInput.value = "14:00";
  elementsById.manualClientName.value = "Ксения";
  elementsById.manualClientPhone.value = "+79997778899";
  await app.submitAdminManualBooking();

  console.log(JSON.stringify({
    sentBodies,
    modalStillOpen: !modalEl.classList._hidden,
    updatedSnapshot: app._manualServicesSnapshot["5"],
    selectHtml: elementsById.manualServiceSelect.innerHTML,
  }));
})();
"""
    payload = _run_miniapp_node(preamble, script_body, modules=("admin_modals.js",))
    assert payload["sentBodies"][0]["expected_price"] == 2400
    assert payload["sentBodies"][0]["expected_duration_minutes"] == 60
    assert payload["modalStillOpen"] is True
    assert payload["updatedSnapshot"]["price"] == 3200
    assert "3200 ₽" in payload["selectHtml"]

def test_miniapp_confirm_action_falls_back_when_webapp_throws_unsupported():
    preamble = """
let fallbackCount = 0;
globalThis.confirm = () => { fallbackCount += 1; return true; };
globalThis.window = {
  location: { pathname: "/miniapp/", search: "", hash: "" },
  addEventListener() {},
  Telegram: {
    WebApp: {
      ready() {},
      expand() {},
      initData: "",
      showConfirm() { throw new Error("WebAppMethodUnsupported"); },
    },
  },
};
globalThis.document = {
  getElementById() { return null; },
  querySelectorAll() { return []; },
  addEventListener() {},
};
"""
    script_body = """
(async () => {
  app.showToast = () => {};
  app.loadMyBookings = async () => {};
  const cancelledUrls = [];
  app.apiRequest = async (url) => {
    cancelledUrls.push(url);
    return { success: true };
  };
  await app.cancelBooking(88);
  console.log(JSON.stringify({ fallbackCount, cancelledUrls }));
})();
"""
    payload = _run_miniapp_node(preamble, script_body, modules=("client_bookings.js",))
    assert payload["fallbackCount"] == 1
    assert payload["cancelledUrls"] == ["/api/bookings/88/cancel"]

def test_miniapp_service_price_step_allows_cents_and_renders_status_on_success():
    html = (MINIAPP_DIR / "index.html").read_text(encoding="utf-8")
    price_input_match = re.search(r'<input[^>]*id="servicePriceInput"[^>]*>', html)
    assert price_input_match is not None
    assert 'step="0.01"' in price_input_match.group(0)

    preamble = """
const elementsById = {
  successIcon: { textContent: "" },
  successTitle: { textContent: "" },
  successDesc: { textContent: "" },
  successDetails: { innerHTML: "" },
};
globalThis.window = {
  location: { pathname: "/miniapp/", search: "", hash: "" },
  addEventListener() {},
  Telegram: { WebApp: { ready() {}, expand() {}, initData: "" } },
};
globalThis.document = {
  getElementById(id) { return elementsById[id] || null; },
  querySelectorAll() { return []; },
  addEventListener() {},
};
"""
    script_body = """
(() => {
  app.renderSuccess(91, {
    serviceName: "Экспресс",
    masterName: "Анна",
    date: "2026-12-25",
    startTime: "15:00",
    status: "confirmed",
  });
  console.log(JSON.stringify({
    title: elementsById.successTitle.textContent,
    desc: elementsById.successDesc.textContent,
    details: elementsById.successDetails.innerHTML,
  }));
})();
"""
    payload = _run_miniapp_node(preamble, script_body, modules=("client_booking.js",))
    assert payload["title"] == "Запись подтверждена"
    assert "подтвердила" in payload["desc"].lower() or "подтвердил" in payload["desc"].lower()
    assert "Подтверждена" in payload["details"]

def test_miniapp_toggle_sends_target_state_and_modal_close_ignores_stale_save():
    preamble = """
const modalEl = {
  _hidden: true,
  classList: {
    add(cls) { if (cls === "hidden") modalEl._hidden = true; },
    remove(cls) { if (cls === "hidden") modalEl._hidden = false; },
    toggle(cls, force) { if (cls === "hidden") modalEl._hidden = force === undefined ? !modalEl._hidden : Boolean(force); },
  },
};
const elementsById = {
  adminServicesCatalogList: { innerHTML: "" },
  adminServiceModal: modalEl,
  adminServiceModalTitle: { textContent: "" },
  editServiceId: { value: "1" },
  serviceCatInput: { value: "Маникюр" },
  serviceNameInput: { value: "Услуга A" },
  serviceDescInput: { value: "" },
  serviceDurationInput: { value: "60" },
  servicePriceInput: { value: "2000" },
  serviceSaveBtn: { disabled: false },
};
globalThis.window = {
  location: { pathname: "/miniapp/", search: "", hash: "" },
  addEventListener() {},
  Telegram: { WebApp: { ready() {}, expand() {}, initData: "" } },
};
globalThis.document = {
  getElementById(id) { return elementsById[id] || null; },
  querySelectorAll() { return []; },
  addEventListener() {},
};
"""
    script_body = """
(async () => {
  app.elements.categoryFilters = { innerHTML: "", querySelectorAll() { return []; } };
  app.elements.servicesList = { innerHTML: "" };
  app.showToast = () => {};
  app.state.admin.servicesRaw = [
    { id: 1, category: "Маникюр", name: "Услуга A", duration_minutes: 60, price: 2000, is_active: true },
    { id: 2, category: "Маникюр", name: "Услуга B", duration_minutes: 90, price: 3000, is_active: true },
  ];

  const toggleBodies = [];
  let resolvePut;
  app.apiRequest = (url, opts = {}) => {
    if (url === "/api/admin/services/1/toggle") {
      toggleBodies.push(JSON.parse(opts.body));
      return Promise.resolve({ id: 1, is_active: false });
    }
    if (url === "/api/admin/services/1" && opts.method === "PUT") {
      return new Promise((resolve) => { resolvePut = resolve; });
    }
    return Promise.resolve([]);
  };

  await app.toggleServiceActive(1);
  app.openServiceModal({ id: 1, category: "Маникюр", name: "Услуга A", duration_minutes: 60, price: 2000, is_active: true });
  const saveFirstPromise = app.submitServiceForm();
  // User quickly opens Service B modal while A is still saving
  app.openServiceModal({ id: 2, category: "Маникюр", name: "Услуга B", duration_minutes: 90, price: 3000, is_active: true });
  resolvePut({ id: 1, is_active: true });
  await saveFirstPromise;

  console.log(JSON.stringify({
    toggleBodies,
    modalHidden: modalEl._hidden,
    currentEditId: String(elementsById.editServiceId.value),
    saveBtnDisabled: elementsById.serviceSaveBtn.disabled,
  }));
})();
"""
    payload = _run_miniapp_node(preamble, script_body, modules=("admin_services.js",))
    assert payload["toggleBodies"] == [{"is_active": False}]
    assert payload["modalHidden"] is False
    assert payload["currentEditId"] == "2"
    assert payload["saveBtnDisabled"] is False

def test_miniapp_stale_submit_response_does_not_override_new_reassign_flow():
    preamble = """
const elementsById = {
  clientNameInput: { value: "Ольга" },
  clientPhoneInput: { value: "+79991112233" },
  clientCommentInput: { value: "" },
  submitBtn: { disabled: false, textContent: "Записаться на маникюр" },
  stepConfirmBackBtn: { disabled: false },
  successDetails: { innerHTML: "" },
  reassignModeBanner: { classList: { add() {}, remove() {} }, innerHTML: "" },
  serviceSummaryChip: { innerHTML: "" },
};
globalThis.window = {
  location: { pathname: "/miniapp/", search: "", hash: "" },
  addEventListener() {},
  scrollTo() {},
  Telegram: { WebApp: { ready() {}, expand() {}, initData: "" } },
};
globalThis.document = {
  getElementById(id) { return elementsById[id] || { classList: { add() {}, remove() {}, toggle() {} }, innerHTML: "" }; },
  querySelectorAll() { return []; },
  addEventListener() {},
};
"""
    script_body = """
(async () => {
  app.elements.reassignModeBanner = elementsById.reassignModeBanner;
  app.elements.serviceSummaryChip = elementsById.serviceSummaryChip;
  app.elements.datesStrip = { querySelector() { return null; } };
  app.state.activeTab = "book";
  app.state.client.currentStep = 4;
  app.state.services = [{ id: 1, name: "Маникюр", duration_minutes: 60, price: 2000 }];
  app.state.client.selectedService = app.state.services[0];
  app.state.client.selectedMaster = { id: 1, full_name: "Анна" };
  app.state.client.selectedDate = "2026-12-20";
  app.state.client.selectedSlot = { startTime: "10:00", endTime: "11:00" };
  app.showToast = () => {};

  let resolveOld;
  app.apiRequest = (url) => {
    if (url === "/api/bookings") {
      return new Promise((resolve) => { resolveOld = resolve; });
    }
    return Promise.resolve({});
  };

  const oldSubmit = app.submitBooking();
  // Flow is superseded by starting a reassign flow before old request returns
  app.startReassignBooking({
    id: 99,
    status: "awaiting_client_choice",
    service_id: 1,
    date: "2026-12-22",
    comment: "Замена",
  });
  resolveOld({ booking_id: 10, status: "pending", master: { id: 1, full_name: "Анна" } });
  await oldSubmit;

  console.log(JSON.stringify({
    step: app.state.client.currentStep,
    reassignId: app.state.client.reassignBookingId,
    successHtml: elementsById.successDetails.innerHTML,
    submittingFlag: app._isSubmittingBooking,
  }));
})();
"""
    payload = _run_miniapp_node(preamble, script_body, modules=("client_booking.js",))
    assert payload["step"] == 2
    assert payload["reassignId"] == 99
    assert payload["successHtml"] == ""
    assert payload["submittingFlag"] is False

def test_miniapp_admin_masters_supports_numeric_id_and_invite_generation():
    preamble = """
let copiedText = null;
const elementsById = {
  adminMastersCatalogList: { innerHTML: "" },
  adminMasterModal: { classList: { remove() {}, add() {}, toggle() {} } },
  adminMasterModalTitle: { textContent: "" },
  editMasterId: { value: "" },
  masterFullNameInput: { value: "" },
  masterSpecInput: { value: "" },
  masterExpInput: { value: "3" },
  masterTelegramInput: { value: "" },
  masterTelegramIdInput: { value: "" },
  masterSaveBtn: { disabled: false },
};
Object.defineProperty(globalThis, "navigator", {
  value: {
    clipboard: {
      async writeText(txt) { copiedText = txt; },
    },
  },
  configurable: true,
});
globalThis.window = {
  location: { pathname: "/miniapp/", search: "", hash: "" },
  addEventListener() {},
  Telegram: { WebApp: { ready() {}, expand() {}, initData: "" } },
};
globalThis.document = {
  getElementById(id) { return elementsById[id] || null; },
  querySelectorAll() { return []; },
  addEventListener() {},
};
"""
    script_body = """
(async () => {
  const calls = [];
  const toasts = [];
  app.showToast = (msg) => { toasts.push(msg); };
  app.refreshMastersCatalog = async () => {};
  app.apiRequest = async (path, opts) => {
    calls.push({ path, method: opts?.method || "GET", body: opts?.body ? JSON.parse(opts.body) : null });
    if (path === "/api/admin/masters" && (!opts || !opts.method)) {
      return [{ id: 1, full_name: "Анна", specialization: "Топ", experience_years: 5, is_active: true, telegram_id: 555666 }];
    }
    if (path === "/api/admin/masters/1/invite" && opts?.method === "POST") {
      return { success: true, master_id: 1, token: "tok123", deep_link: "https://t.me/studio_bot?start=bind_tok123" };
    }
    return { success: true };
  };

  await app.loadAdminMasters();
  app.openMasterModalById(1);
  const prefilledTgId = elementsById.masterTelegramIdInput.value;
  elementsById.masterTelegramIdInput.value = "777888";
  await app.submitMasterForm();
  await app.generateMasterInvite(1);

  console.log(JSON.stringify({
    mastersHtml: elementsById.adminMastersCatalogList.innerHTML,
    prefilledTgId,
    putBody: calls.find((c) => c.method === "PUT")?.body,
    copiedText,
    toasts,
  }));
})();
"""
    payload = _run_miniapp_node(preamble, script_body, modules=("client_catalog.js", "admin_masters.js"))
    assert "ID: 555666" in payload["mastersHtml"]
    assert "generateMasterInvite(1" in payload["mastersHtml"]
    assert payload["prefilledTgId"] == "555666"
    assert payload["putBody"]["telegram_id"] == 777888
    assert payload["copiedText"] == "https://t.me/studio_bot?start=bind_tok123"
    assert any("https://t.me/studio_bot?start=bind_tok123" in msg for msg in payload["toasts"])


def test_miniapp_falsy_zero_experience_analytics_and_fail_closed_dev_banner():
    preamble = """
globalThis.window = {
  location: { pathname: "/miniapp/" },
  addEventListener() {},
  Telegram: { WebApp: { ready() {}, expand() {}, initData: "", colorScheme: "light", onEvent() {} } },
};
const classLists = { devBanner: new Set(["hidden"]) };
const els = {
  devBanner: {
    classList: {
      add(c) { classLists.devBanner.add(c); },
      remove(c) { classLists.devBanner.delete(c); },
      toggle(c, force) { force ? classLists.devBanner.add(c) : classLists.devBanner.delete(c); },
      contains(c) { return classLists.devBanner.has(c); },
    },
  },
  devUserSelect: { addEventListener() {} },
  adminStatRevenue: { textContent: "" },
  adminStatAvg: { textContent: "" },
  adminStatCompleted: { textContent: "" },
  adminStatOccupancy: { textContent: "" },
  adminOccupancyBar: { style: {} },
  adminStatOccupancySub: { textContent: "" },
  adminStatPending: { textContent: "" },
  adminStatConfirmed: { textContent: "" },
};
globalThis.document = {
  body: { classList: { add() {}, remove() {}, toggle() {} } },
  getElementById(id) { return els[id] || null; },
  querySelectorAll() { return []; },
  addEventListener() {},
};
"""
    script_body = """
(async () => {
  app.elements = els;
  app.state.salonInfo = { booking_rules: { work_start_hour: null, work_end_hour: null } };
  app.checkEnvironment();
  const isDevBeforeServer = app.state.isDev;
  const bannerHiddenBeforeServer = els.devBanner.classList.contains("hidden");
  const expZero = app.formatExperience(0);
  const expTwo = app.formatExperience(2);

  app.apiRequest = async () => ({
    stats: { revenue: 1000, completed: 1, confirmed: 0, pending: 0, avg_check: 1000 },
    bookings: [{ master_id: 1, status: "completed", start_time: "10:00", end_time: "11:00" }],
  });
  app.state.masters = [{ id: 1 }];
  app.state.admin.date = "2026-12-30";
  await app.renderAdminAnalytics();
  const occText = els.adminStatOccupancy.textContent;

  console.log(JSON.stringify({ isDevBeforeServer, bannerHiddenBeforeServer, expZero, expTwo, occText }));
})();
"""
    payload = _run_miniapp_node(preamble, script_body, modules=("client_catalog.js", "admin_analytics.js"))
    assert payload["isDevBeforeServer"] is False
    assert payload["bannerHiddenBeforeServer"] is True
    assert payload["expZero"] != "Опыт от 1 года"
    assert payload["expTwo"] == "Стаж: 2 года"
    # With fallback 10..21 (660 min) and 60 min booked, occupancy must not collapse to 100%
    assert payload["occText"] != "100%"

