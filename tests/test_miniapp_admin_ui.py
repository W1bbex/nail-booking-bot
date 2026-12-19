from __future__ import annotations

from tests.miniapp_node_helper import _run_miniapp_node


def test_miniapp_admin_analytics_resets_stale_data_on_date_change_error():
    preamble = """
const elementsById = {
  adminDateInput: { value: "" },
  adminSelectedDateLabel: { textContent: "" },
  analyticsDateLabel: { textContent: "" },
  adminKpiRevenueLabel: { textContent: "" },
  adminKpiRevenue: { textContent: "" },
  adminKpiTotal: { textContent: "" },
  adminKpiPending: { textContent: "" },
  adminBookingsList: { innerHTML: "" },
  adminBlocksList: { innerHTML: "" },
  adminMasterStatsList: { innerHTML: "" },
  analyticsRevenue: { textContent: "" },
  analyticsAvgCheck: { textContent: "" },
  analyticsCompleted: { textContent: "" },
  analyticsOccupancy: { textContent: "" },
};
globalThis.window = {
  location: { pathname: "/miniapp/", search: "", hash: "" },
  addEventListener() {},
  Telegram: { WebApp: { ready() {}, expand() {}, initData: "" } },
};
globalThis.document = {
  getElementById(id) {
    return elementsById[id] || { classList: { add() {}, remove() {}, toggle() {} }, innerHTML: "", textContent: "" };
  },
  querySelectorAll() { return []; },
  addEventListener() {},
};
console.error = () => {};
"""
    script_body = """
(async () => {
  app.state.masters = [{ id: 1, full_name: "Анна", is_active: true }];
  app.state.salonInfo = { booking_rules: { work_start_hour: 10, work_end_hour: 12 } };

  let mode = "ok";
  let rejectSecond = null;
  app.apiRequest = () => {
    if (mode === "ok") {
      return Promise.resolve({
        date: "2026-12-10",
        stats: { completed: 1, confirmed: 0, pending: 0, total: 1, revenue: 3000, avg_check: 3000 },
        bookings: [
          { id: 1, master_id: 1, master_name: "Анна", client_name: "Ольга", service_name: "Маникюр", service_price: 3000, start_time: "10:00", end_time: "11:00", status: "completed" },
        ],
        blocked_intervals: [],
      });
    }
    return new Promise((_resolve, reject) => {
      rejectSecond = reject;
    });
  };

  app.state.admin.date = "2026-12-10";
  await app.loadAdminSchedule();
  const initialAnalyticsRevenue = elementsById.analyticsRevenue.textContent;
  const initialMasterStatsHtml = elementsById.adminMasterStatsList.innerHTML;

  mode = "defer_error";
  app.setAdminDate("2026-12-11");
  const loadingState = {
    rev: elementsById.analyticsRevenue.textContent,
    avg: elementsById.analyticsAvgCheck.textContent,
    comp: elementsById.analyticsCompleted.textContent,
    occ: elementsById.analyticsOccupancy.textContent,
    html: elementsById.adminMasterStatsList.innerHTML,
  };

  rejectSecond(new Error("Network offline"));
  await new Promise((resolve) => setTimeout(resolve, 0));
  app.switchAdminSubtab("analytics");

  console.log(JSON.stringify({
    initialAnalyticsRevenue,
    initialMasterStatsHtml,
    loadingState,
    errorState: {
      analyticsRevenue: elementsById.analyticsRevenue.textContent,
      analyticsAvgCheck: elementsById.analyticsAvgCheck.textContent,
      analyticsCompleted: elementsById.analyticsCompleted.textContent,
      analyticsOccupancy: elementsById.analyticsOccupancy.textContent,
      kpiRevenue: elementsById.adminKpiRevenue.textContent,
      kpiTotal: elementsById.adminKpiTotal.textContent,
      kpiPending: elementsById.adminKpiPending.textContent,
      html: elementsById.adminMasterStatsList.innerHTML,
      analyticsDateLabel: elementsById.analyticsDateLabel.textContent,
    },
  }));
})();
"""
    payload = _run_miniapp_node(preamble, script_body, modules=("admin.js", "admin_analytics.js"))
    assert "3" in payload["initialAnalyticsRevenue"]
    assert "Анна" in payload["initialMasterStatsHtml"]

    assert payload["loadingState"]["rev"] == "—"
    assert payload["loadingState"]["avg"] == "—"
    assert payload["loadingState"]["comp"] == "—"
    assert payload["loadingState"]["occ"] == "—"
    assert "Загружаем аналитику" in payload["loadingState"]["html"]

    err = payload["errorState"]
    assert err["analyticsDateLabel"] == "11.12.2026"
    assert err["analyticsRevenue"] == "—"
    assert err["analyticsAvgCheck"] == "—"
    assert err["analyticsCompleted"] == "—"
    assert err["analyticsOccupancy"] == "—"
    assert err["kpiRevenue"] == "—"
    assert err["kpiTotal"] == "—"
    assert err["kpiPending"] == "—"
    assert "Ошибка загрузки" in err["html"]
    assert "Network offline" in err["html"]
    assert "Анна" not in err["html"]
    assert "3 000" not in err["html"]

def test_miniapp_reassign_booking_mode_submits_to_reassign_endpoint():
    preamble = """
const elementsById = {
  reassignModeBanner: { classList: { add() {}, remove() {} }, innerHTML: "" },
  clientNameInput: { value: "Алина" },
  clientPhoneInput: { value: "+79995551122" },
  clientCommentInput: { value: "" },
  submitBtn: { disabled: false, textContent: "Записаться на маникюр" },
  stepConfirmBackBtn: { disabled: false },
  successDetails: { innerHTML: "" },
  serviceSummaryChip: { innerHTML: "" },
};
globalThis.window = {
  location: { pathname: "/miniapp/", search: "?reassign_booking_id=42", hash: "" },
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
  const calls = [];
  app.elements.reassignModeBanner = elementsById.reassignModeBanner;
  app.elements.serviceSummaryChip = elementsById.serviceSummaryChip;
  app.elements.datesStrip = { querySelector() { return null; } };
  app.state.services = [{ id: 1, name: "Маникюр", duration_minutes: 60, price: 2000 }];
  app.state.activeTab = "book";
  app.showToast = () => {};
  app.setStep = (s) => { app.state.client.currentStep = s; };
  app.apiRequest = async (url, opts) => {
    calls.push({ url, method: opts?.method || "GET" });
    if (url === "/api/bookings") {
      return [{
        id: 42,
        status: "awaiting_client_choice",
        service_id: 1,
        master_id: 1,
        date: "2026-12-15",
        start_time: "12:00",
        comment: "Френч",
      }];
    }
    return { booking_id: 42, status: "pending", master: { id: 2, full_name: "Мария" } };
  };

  const parsedId = app.getInitialReassignBookingId();
  await app.initReassignBookingMode(parsedId);
  const stepAfterInit = app.state.client.currentStep;
  const btnTextBeforeSubmit = (() => {
    app.state.client.selectedMaster = { id: 2, full_name: "Мария" };
    app.state.client.selectedDate = "2026-12-15";
    app.state.client.selectedSlot = { startTime: "12:00", endTime: "13:00" };
    document.getElementById("receiptService").textContent = "";
    app.renderReceipt();
    return elementsById.submitBtn.textContent;
  })();

  await app.submitBooking();
  console.log(JSON.stringify({
    parsedId,
    stepAfterInit,
    btnTextBeforeSubmit,
    calls,
    remainingReassignId: app.state.client.reassignBookingId,
  }));
})();
"""
    payload = _run_miniapp_node(preamble, script_body, modules=("client_booking.js",))
    assert payload["parsedId"] == 42
    assert payload["stepAfterInit"] == 2
    assert payload["btnTextBeforeSubmit"] == "Обновить заявку"
    assert payload["calls"] == [
        {"url": "/api/bookings", "method": "GET"},
        {"url": "/api/bookings/42/reassign", "method": "POST"},
    ]
    assert payload["remainingReassignId"] is None

def test_miniapp_studio_settings_preserves_non_list_iana_timezone():
    preamble = """
const tzOptions = [{ value: "Europe/Moscow" }, { value: "Asia/Vladivostok" }];
const tzSelect = {
  value: "Europe/Moscow",
  options: tzOptions,
  querySelectorAll() { return []; },
  appendChild(opt) { tzOptions.push(opt); },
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
  const sentPayloads = [];
  app.showToast = () => {};
  app.apiRequest = async (_url, opts) => {
    const parsed = JSON.parse(opts.body);
    sentPayloads.push(parsed);
    return { salon: { ...parsed, timezone: parsed.timezone || "Asia/Yakutsk" } };
  };
  app.state.salonInfo = {
    salon: {
      name: "Atelier",
      address: "ул. Ленина 1",
      working_hours: "10:00 - 21:00",
      phone: "+79990000000",
      timezone: "Asia/Yakutsk",
    },
    booking_rules: { work_start_hour: 10, work_end_hour: 21 },
  };
  app.loadAdminStudioSettings();
  const loadedTz = elementsById.studioTimezoneInput.value;

  elementsById.studioAddressInput.value = "ул. Ленина 2";
  await app.submitStudioSettings();

  elementsById.studioTimezoneInput.value = "Asia/Vladivostok";
  await app.submitStudioSettings();

  console.log(JSON.stringify({
    loadedTz,
    optionsCount: elementsById.studioTimezoneInput.options.length,
    firstPayload: sentPayloads[0],
    secondPayload: sentPayloads[1],
  }));
})();
"""
    payload = _run_miniapp_node(preamble, script_body, modules=("admin_studio.js",))
    assert payload["loadedTz"] == "Asia/Yakutsk"
    assert payload["optionsCount"] == 3
    assert "timezone" not in payload["firstPayload"]
    assert payload["secondPayload"]["timezone"] == "Asia/Vladivostok"

def test_miniapp_blocks_list_clears_on_error_and_guards_stale_date():
    preamble = """
const elementsById = {
  adminBookingsList: { innerHTML: "" },
  adminBlocksList: { innerHTML: "" },
  adminDateToday: { classList: { add() {}, remove() {} } },
  adminDateTomorrow: { classList: { add() {}, remove() {} } },
  adminDateInput: { value: "" },
  adminSelectedDateLabel: { textContent: "" },
  analyticsDateLabel: { textContent: "" },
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
  getElementById(id) { return elementsById[id] || { classList: { add() {}, remove() {} }, innerHTML: "", textContent: "" }; },
  querySelectorAll() { return []; },
  addEventListener() {},
};
"""
    script_body = """
(async () => {
  const deleteCalls = [];
  let failSecond = false;
  app.showToast = () => {};
  app.renderAdminBookings = () => {};
  app.renderAdminAnalytics = () => {};
  app.apiRequest = async (url, opts) => {
    if (opts?.method === "DELETE") {
      deleteCalls.push(url);
      return { success: true };
    }
    if (failSecond) {
      throw new Error("Offline");
    }
    return {
      date: "2026-12-10",
      stats: { revenue: 0, total: 0, pending: 0 },
      bookings: [],
      blocked_intervals: [{ id: 7, start_time: "12:00", end_time: "13:00", master_name: "Анна", reason: "Обед" }],
    };
  };

  app.state.admin.date = "2026-12-10";
  await app.loadAdminSchedule();
  const initialBlocksHtml = elementsById.adminBlocksList.innerHTML;

  failSecond = true;
  app.setAdminDate("2026-12-11");
  await new Promise((r) => setTimeout(r, 0));
  const errorBlocksHtml = elementsById.adminBlocksList.innerHTML;

  await app.adminDeleteBlock(7, null, "2026-12-10");
  await app.adminDeleteBlock(8, null, "2026-12-11");

  console.log(JSON.stringify({ initialBlocksHtml, errorBlocksHtml, deleteCalls }));
})();
"""
    payload = _run_miniapp_node(preamble, script_body, modules=("admin.js", "admin_modals.js"))
    assert "adminDeleteBlock(7, this, '2026-12-10')" in payload["initialBlocksHtml"]
    assert "adminDeleteBlock" not in payload["errorBlocksHtml"]
    assert "Offline" in payload["errorBlocksHtml"]
    assert payload["deleteCalls"] == ["/api/admin/block/8?expected_date=2026-12-11"]

def test_miniapp_phone_mask_preserves_plus_and_international_plus8():
    preamble = """
const inputListeners = {};
const elementsById = {
  clientPhoneInput: {
    value: "",
    addEventListener(ev, fn) { inputListeners[ev] = fn; },
  },
  manualClientPhone: null,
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
app.initPhoneMask();
const onInput = inputListeners["input"];

const evPlus = { inputType: "insertText", target: { value: "+" } };
onInput(evPlus);

const evJapan = { inputType: "insertFromPaste", target: { value: "+81 3 1234 5678" } };
onInput(evJapan);

const evRu = { inputType: "insertText", target: { value: "89991112233" } };
onInput(evRu);

const evDelPlus = { inputType: "deleteContentBackward", target: { value: "+" } };
onInput(evDelPlus);

console.log(JSON.stringify({
  plusVal: evPlus.target.value,
  japanVal: evJapan.target.value,
  ruVal: evRu.target.value,
  delPlusVal: evDelPlus.target.value,
}));
"""
    payload = _run_miniapp_node(preamble, script_body, modules=())
    assert payload["plusVal"] == "+"
    assert payload["japanVal"] == "+81312345678"
    assert payload["ruVal"] == "+7 (999) 111-22-33"
    assert payload["delPlusVal"] == ""

def test_miniapp_client_bookings_respects_server_can_cancel():
    preamble = """
const elementsById = {
  myBookingsList: { innerHTML: "" },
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
  app.apiRequest = async () => ([
    {
      id: 1,
      date: "2026-12-15",
      start_time: "10:00",
      end_time: "11:00",
      status: "confirmed",
      service_name: "Маникюр",
      service_price: 2000,
      master_name: "Анна",
      can_cancel: false,
      cancel_disabled_reason: "Самостоятельная отмена возможна не позднее чем за 2 ч.",
    },
    {
      id: 2,
      date: "2026-12-20",
      start_time: "12:00",
      end_time: "13:00",
      status: "confirmed",
      service_name: "Педикюр",
      service_price: 2500,
      master_name: "Мария",
      can_cancel: true,
      cancel_disabled_reason: null,
    },
  ]);
  await app.loadMyBookings();
  console.log(JSON.stringify({ bookingsHtml: elementsById.myBookingsList.innerHTML }));
})();
"""
    payload = _run_miniapp_node(preamble, script_body, modules=("client_bookings.js",))
    assert "app.cancelBooking(1" not in payload["bookingsHtml"]
    assert "не позднее чем за 2 ч." in payload["bookingsHtml"]
    assert "app.cancelBooking(2" in payload["bookingsHtml"]

def test_miniapp_reassign_from_success_my_bookings_preserves_id_and_comment_isolation():
    preamble = """
const elementsById = {
  reassignModeBanner: { classList: { add() {}, remove() {} }, innerHTML: "" },
  clientNameInput: { value: "Алина" },
  clientPhoneInput: { value: "+79995551122" },
  clientCommentInput: { value: "" },
  submitBtn: { disabled: false, textContent: "Записаться на маникюр" },
  stepConfirmBackBtn: { disabled: false },
  successDetails: { innerHTML: "" },
  serviceSummaryChip: { innerHTML: "" },
  slotsContainer: { innerHTML: "" },
  bookView: { classList: { toggle() {} } },
  myBookingsView: { classList: { toggle() {} } },
  aboutView: { classList: { toggle() {} } },
  adminView: { classList: { toggle() {} } },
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
  const requests = [];
  app.elements.reassignModeBanner = elementsById.reassignModeBanner;
  app.elements.serviceSummaryChip = elementsById.serviceSummaryChip;
  app.elements.slotsContainer = elementsById.slotsContainer;
  app.elements.datesStrip = { querySelector() { return null; } };
  app.elements.bookView = elementsById.bookView;
  app.elements.myBookingsView = elementsById.myBookingsView;
  app.elements.aboutView = elementsById.aboutView;
  app.elements.adminView = elementsById.adminView;
  app.state.services = [{ id: 1, name: "Маникюр", duration_minutes: 60, price: 2000 }];
  app.showToast = () => {};
  app.loadMyBookings = async () => {};
  app.apiRequest = async (url, opts) => {
    requests.push({ url, body: opts?.body ? JSON.parse(opts.body) : null });
    if (url.startsWith("/api/slots")) return [];
    return { booking_id: 21, status: "pending", master: { id: 2, full_name: "Мария" } };
  };

  // Start after step 5 success screen, move to my_bookings, then open reassign
  app.state.client.currentStep = 5;
  await app.showTab("my_bookings");
  app.startReassignBooking({
    id: 20,
    status: "awaiting_client_choice",
    service_id: 1,
    date: "2026-12-15",
    start_time: "12:00",
    comment: "Комментарий А",
  });
  const commentAfterA = elementsById.clientCommentInput.value;
  app.clearReassignMode();
  const commentAfterClear = elementsById.clientCommentInput.value;

  app.state.client.currentStep = 5;
  await app.showTab("my_bookings");
  app.startReassignBooking({
    id: 21,
    status: "awaiting_client_choice",
    service_id: 1,
    date: "2026-12-16",
    start_time: "14:00",
    comment: "Комментарий Б",
  });
  const idAfterStart = app.state.client.reassignBookingId;
  app.state.client.selectedMaster = { id: 2, full_name: "Мария" };
  app.state.client.selectedDate = "2026-12-16";
  app.state.client.selectedSlot = { startTime: "14:00", endTime: "15:00" };
  await app.loadSlots();
  await app.submitBooking();

  // Also test entering reassign for booking without comment after a dirty field
  app.startReassignBooking({
    id: 22,
    status: "awaiting_client_choice",
    service_id: 1,
    date: "2026-12-17",
    start_time: "15:00",
    comment: null,
  });
  const commentForEmptyB = elementsById.clientCommentInput.value;

  console.log(JSON.stringify({
    commentAfterA,
    commentAfterClear,
    idAfterStart,
    commentForEmptyB,
    requests,
  }));
})();
"""
    payload = _run_miniapp_node(preamble, script_body, modules=("client_booking.js",))
    assert payload["commentAfterA"] == "Комментарий А"
    assert payload["commentAfterClear"] == ""
    assert payload["idAfterStart"] == 21
    assert payload["commentForEmptyB"] == ""
    slot_req = next(r for r in payload["requests"] if r["url"].startswith("/api/slots"))
    assert "reassign_booking_id=21" in slot_req["url"]
    post_req = next(r for r in payload["requests"] if r["body"] is not None)
    assert post_req["url"] == "/api/bookings/21/reassign"
    assert post_req["body"]["comment"] == "Комментарий Б"
    assert post_req["body"]["expected_price"] == 2000
    assert post_req["body"]["expected_duration_minutes"] == 60

def test_miniapp_studio_second_save_syncs_server_timezone():
    preamble = """
const tzOptions = [{ value: "Europe/Moscow" }, { value: "Asia/Vladivostok" }];
const tzSelect = {
  value: "Europe/Moscow",
  options: tzOptions,
  querySelectorAll() { return []; },
  appendChild(opt) { tzOptions.push(opt); },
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
  const studioPayloads = [];
  let responseTz = "Asia/Vladivostok";
  app.showToast = () => {};
  app.apiRequest = async (_url, opts) => {
    const parsed = JSON.parse(opts.body);
    studioPayloads.push(parsed);
    return { salon: { ...parsed, timezone: responseTz } };
  };

  app.state.salonInfo = {
    salon: {
      name: "Atelier",
      address: "ул. Ленина 1",
      working_hours: "10:00 - 21:00",
      phone: "+79990000000",
      timezone: "Europe/Moscow",
    },
    booking_rules: { work_start_hour: 10, work_end_hour: 21 },
  };
  app.loadAdminStudioSettings();

  elementsById.studioNameInput.value = "Atelier 2";
  await app.submitStudioSettings();
  const tzAfterFirstSave = tzSelect.value;

  elementsById.studioNameInput.value = "Atelier 3";
  await app.submitStudioSettings();

  responseTz = "Asia/Sakhalin";
  elementsById.studioNameInput.value = "Atelier 4";
  await app.submitStudioSettings();
  const tzAfterCustomSave = tzSelect.value;

  console.log(JSON.stringify({ studioPayloads, tzAfterFirstSave, tzAfterCustomSave }));
})();
"""
    payload = _run_miniapp_node(preamble, script_body, modules=("admin_studio.js",))
    assert "timezone" not in payload["studioPayloads"][0]
    assert "timezone" not in payload["studioPayloads"][1]
    assert payload["tzAfterFirstSave"] == "Asia/Vladivostok"
    assert payload["tzAfterCustomSave"] == "Asia/Sakhalin"

def test_miniapp_block_delete_passes_interval_token():
    preamble = """
const elementsById = {
  adminBlocksList: { innerHTML: "" },
  adminBookingsList: { innerHTML: "" },
  adminDateToday: { classList: { add() {}, remove() {} } },
  adminDateTomorrow: { classList: { add() {}, remove() {} } },
  adminDateInput: { value: "" },
  adminSelectedDateLabel: { textContent: "" },
  analyticsDateLabel: { textContent: "" },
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
  querySelectorAll() { return []; },
  addEventListener() {},
};
"""
    script_body = """
(async () => {
  const deleteUrls = [];
  app.showToast = () => {};
  app.renderAdminBookings = () => {};
  app.renderAdminAnalytics = () => {};
  app.apiRequest = async (url, opts) => {
    if (opts?.method === "DELETE") {
      deleteUrls.push(url);
      return { success: true };
    }
    return {
      date: "2026-12-12",
      stats: { revenue: 0, total: 0, pending: 0 },
      bookings: [],
      blocked_intervals: [
        { id: 9, start_time: "10:00", end_time: "11:00", master_name: "Анна", reason: "Обед", token: "abc123def456" },
      ],
    };
  };

  app.state.admin.date = "2026-12-12";
  await app.loadAdminSchedule();
  const blocksHtml = elementsById.adminBlocksList.innerHTML;
  await app.adminDeleteBlock(9, null, "2026-12-12", "abc123def456");

  console.log(JSON.stringify({ blocksHtml, deleteUrls }));
})();
"""
    payload = _run_miniapp_node(preamble, script_body, modules=("admin.js", "admin_modals.js"))
    assert "abc123def456" in payload["blocksHtml"]
    assert payload["deleteUrls"] == ["/api/admin/block/9?expected_date=2026-12-12&expected_token=abc123def456"]
