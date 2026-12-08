import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

MINIAPP_DIR = Path(__file__).resolve().parents[1] / "miniapp"
ALL_MODULES = (
    "client_booking.js",
    "client_bookings.js",
    "admin.js",
    "admin_analytics.js",
    "admin_services.js",
    "admin_masters.js",
    "admin_studio.js",
    "admin_modals.js",
)


def _run_miniapp_node(
    preamble: str,
    script_body: str,
    modules: tuple[str, ...] = ALL_MODULES,
) -> dict:
    """Execute a Mini App harness script in Node.js and parse JSON stdout."""
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("Node.js runtime not installed")

    app_js = (MINIAPP_DIR / "app.js").read_text(encoding="utf-8")
    app_core = app_js.split("// Start application on DOM content loaded", 1)[0]
    module_js = "\n".join((MINIAPP_DIR / name).read_text(encoding="utf-8") for name in modules)
    full_script = f"{preamble}\n{app_core}\n{module_js}\n{script_body}"
    res = subprocess.run(
        [node_bin, "-"],
        input=full_script,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout.strip())


def test_miniapp_toggle_service_active_preserves_admin_date_and_client_inputs():
    preamble = """
const elements = {
  clientPhoneInput: { value: "+7 (999) 123-45-67" },
  clientNameInput: { value: "Мария" },
  categoryFilters: { innerHTML: "", querySelectorAll: () => [] },
  servicesList: { innerHTML: "" },
  adminServicesCatalogList: { innerHTML: "" },
  toast: { textContent: "", classList: { add() {}, remove() {}, toggle() {} } },
};
globalThis.window = {
  location: { pathname: "/miniapp/", search: "", hash: "" },
  addEventListener() {},
  Telegram: { WebApp: { ready() {}, expand() {}, initData: "" } },
};
globalThis.document = {
  getElementById(id) { return elements[id] || null; },
  querySelectorAll() { return []; },
  addEventListener() {},
};
const fetchedPaths = [];
globalThis.fetch = async (url) => {
  fetchedPaths.push(url);
  if (url === "/api/admin/services/1/toggle") {
    return { ok: true, json: async () => ({ id: 1, is_active: false }) };
  }
  if (url === "/api/admin/services") {
    return { ok: true, json: async () => ([{ id: 1, category: "Маникюр", name: "Классика", duration_minutes: 60, price: 1500, is_active: false }]) };
  }
  if (url === "/api/services") {
    return { ok: true, json: async () => ([{ id: 2, category: "Педикюр", name: "Педикюр", duration_minutes: 60, price: 2000 }]) };
  }
  throw new Error("Unexpected fetch: " + url);
};
"""
    script_body = """
(async () => {
  app.state.admin.date = "2026-12-20";
  await app.toggleServiceActive(1);
  console.log(JSON.stringify({
    adminDate: app.state.admin.date,
    phone: elements.clientPhoneInput.value,
    name: elements.clientNameInput.value,
    servicesCount: app.state.services.length,
    fetchedPaths,
  }));
})();
"""
    payload = _run_miniapp_node(preamble, script_body)
    assert payload["adminDate"] == "2026-12-20"
    assert payload["phone"] == "+7 (999) 123-45-67"
    assert payload["name"] == "Мария"
    assert payload["servicesCount"] == 1
    assert "/api/salon" not in payload["fetchedPaths"]
    assert "/api/me" not in payload["fetchedPaths"]


def test_miniapp_scripts_expose_all_html_handlers():
    html = (MINIAPP_DIR / "index.html").read_text(encoding="utf-8")
    local_scripts = [
        src.split("?", 1)[0]
        for src in re.findall(r'<script\s+src="([^"]+)"', html)
        if not src.startswith("http")
    ]
    for expected in (
        "client_booking.js",
        "client_bookings.js",
        "admin_services.js",
        "admin_masters.js",
        "admin_analytics.js",
        "admin_studio.js",
    ):
        assert expected in local_scripts
        assert (MINIAPP_DIR / expected).is_file()

    referenced_methods = sorted(set(re.findall(r"\bapp\.([A-Za-z_][A-Za-z0-9_]*)\(", html)))
    assert len(referenced_methods) >= 15

    preamble = """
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
"""
    modules_only = tuple(src for src in local_scripts if src != "app.js")
    script_body = f"""
const required = {json.dumps(referenced_methods)};
const missing = required.filter((name) => typeof app[name] !== "function");
console.log(JSON.stringify({{ missing }}));
"""
    payload = _run_miniapp_node(preamble, script_body, modules=modules_only)
    assert payload == {"missing": []}


def test_miniapp_date_strip_uses_inclusive_horizon_and_success_uses_snapshot():
    preamble = """
const elementsById = {
  clientNameInput: { value: "Ольга" },
  clientPhoneInput: { value: "+79991112233" },
  clientCommentInput: { value: "" },
  submitBtn: { disabled: false, textContent: "" },
  stepConfirmBackBtn: { disabled: false },
  successDetails: { innerHTML: "" },
};
globalThis.window = {
  location: { pathname: "/miniapp/", search: "", hash: "" },
  addEventListener() {},
  scrollTo() {},
  Telegram: { WebApp: { ready() {}, expand() {}, initData: "" } },
};
globalThis.document = {
  getElementById(id) { return elementsById[id] || { classList: { add() {}, remove() {} } }; },
  querySelectorAll() { return []; },
  addEventListener() {},
};
"""
    script_body = """
app.elements.datesStrip = { innerHTML: "" };
app.state.salonInfo = { booking_rules: { horizon_days: 7 } };
app.initDateStrip();
const renderedDatesCount = (app.elements.datesStrip.innerHTML.match(/data-date="/g) || []).length;

app.state.client.selectedService = { id: 1, name: "Маникюр 60" };
app.state.client.selectedMaster = { id: 1, full_name: "Анна" };
app.state.client.selectedDate = "2026-12-10";
app.state.client.selectedSlot = { startTime: "10:00" };
app.state.client.currentStep = 4;

let resolveApi;
app.apiRequest = () => new Promise((resolve) => { resolveApi = resolve; });
app.showToast = () => {};
app.setStep = () => {};

const pending = app.submitBooking();
app.state.client.selectedDate = "2026-12-12";
app.state.client.selectedSlot = { startTime: "16:30" };
resolveApi({ booking_id: 42, master: { id: 1, full_name: "Анна" } });

pending.then(() => {
  console.log(JSON.stringify({
    renderedDatesCount,
    successHtml: elementsById.successDetails.innerHTML,
  }));
});
"""
    parsed = _run_miniapp_node(preamble, script_body, modules=("client_booking.js",))
    assert parsed["renderedDatesCount"] == 8
    assert "10.12.2026 в 10:00" in parsed["successHtml"]
    assert "12.12.2026" not in parsed["successHtml"]
    assert "16:30" not in parsed["successHtml"]


def test_miniapp_submit_locks_back_and_late_response_off_tab_does_not_force_step5():
    preamble = """
const backEvents = [];
const elementsById = {
  clientNameInput: { value: "Ольга" },
  clientPhoneInput: { value: "+79991112233" },
  clientCommentInput: { value: "" },
  submitBtn: { disabled: false, textContent: "Записаться на маникюр" },
  stepConfirmBackBtn: { disabled: false },
  successDetails: { innerHTML: "" },
};
globalThis.window = {
  location: { pathname: "/miniapp/", search: "", hash: "" },
  addEventListener() {},
  scrollTo() {},
  Telegram: {
    WebApp: {
      ready() {},
      expand() {},
      initData: "",
      BackButton: {
        show() { backEvents.push("show"); },
        hide() { backEvents.push("hide"); },
        onClick() {},
      },
    },
  },
};
globalThis.document = {
  getElementById(id) { return elementsById[id] || { classList: { add() {}, remove() {}, toggle() {} }, innerHTML: "" }; },
  querySelectorAll() { return []; },
  addEventListener() {},
};
"""
    script_body = """
(async () => {
  app.elements.tabBook = { classList: { toggle() {} } };
  app.elements.tabBookings = { classList: { toggle() {} } };
  app.elements.tabAdmin = { classList: { toggle() {} } };
  app.elements.datesStrip = { innerHTML: "" };
  app.elements.timeSlotsContainer = { innerHTML: "" };

  app.state.activeTab = "book";
  app.state.client.currentStep = 4;
  app.state.client.selectedService = { id: 1, name: "Маникюр 60" };
  app.state.client.selectedMaster = { id: 1, full_name: "Анна" };
  app.state.client.selectedDate = "2026-12-10";
  app.state.client.selectedSlot = { startTime: "10:00" };

  let resolveApi;
  const toasts = [];
  const stepsSet = [];
  app.apiRequest = (path) => {
    if (path === "/api/bookings") {
      return new Promise((resolve) => { resolveApi = resolve; });
    }
    return Promise.resolve([]);
  };
  app.showToast = (msg) => { toasts.push(msg); };
  const origSetStep = app.setStep.bind(app);
  app.setStep = (n) => { stepsSet.push(n); origSetStep(n); };

  const pending = app.submitBooking();
  const submitDisabledDuringFlight = elementsById.submitBtn.disabled;
  const backBtnDisabledDuringFlight = elementsById.stepConfirmBackBtn.disabled;

  // Attempt to press Back while POST is in flight -> blocked
  app.prevStep();
  const stepAfterLockedPrev = app.state.client.currentStep;

  // Switch tab before server responds
  app.loadMyBookings = async () => {};
  await app.showTab("my_bookings");
  const tabBeforeResolve = app.state.activeTab;

  resolveApi({ booking_id: 77, master: { id: 1, full_name: "Анна" } });
  await pending;

  console.log(JSON.stringify({
    submitDisabledDuringFlight,
    backBtnDisabledDuringFlight,
    stepAfterLockedPrev,
    tabBeforeResolve,
    tabAfterResolve: app.state.activeTab,
    stepAfterOffTabResolve: app.state.client.currentStep,
    submittingFlagAfterResolve: app._isSubmittingBooking,
    submitBtnDisabledAfterResolve: elementsById.submitBtn.disabled,
    backBtnDisabledAfterResolve: elementsById.stepConfirmBackBtn.disabled,
    successHtml: elementsById.successDetails.innerHTML,
    stepsSet,
    toasts,
    backEvents,
  }));
})();
"""
    payload = _run_miniapp_node(preamble, script_body, modules=("client_booking.js", "client_bookings.js"))
    assert payload["submitDisabledDuringFlight"] is True
    assert payload["backBtnDisabledDuringFlight"] is True
    assert payload["stepAfterLockedPrev"] == 4
    assert payload["tabBeforeResolve"] == "my_bookings"
    assert payload["tabAfterResolve"] == "my_bookings"
    assert 5 not in payload["stepsSet"]
    assert payload["successHtml"] == ""
    assert payload["stepAfterOffTabResolve"] == 1
    assert payload["submittingFlagAfterResolve"] is False
    assert payload["submitBtnDisabledAfterResolve"] is False
    assert payload["backBtnDisabledAfterResolve"] is False
    assert any("#77" in msg for msg in payload["toasts"])
    assert payload["backEvents"][-1] == "hide"


def test_miniapp_load_admin_schedule_aborts_stale_requests():
    preamble = """
const elementsById = {
  adminBookingsList: { innerHTML: "" },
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
  getElementById(id) { return elementsById[id] || null; },
  querySelectorAll() { return []; },
  addEventListener() {},
};
"""
    script_body = """
(async () => {
  app.state.admin.date = "2026-12-10";
  const deferred = [];
  let abortedCount = 0;
  app.apiRequest = (_path, options = {}) => new Promise((resolve, reject) => {
    const idx = deferred.length;
    options.signal?.addEventListener("abort", () => {
      abortedCount += 1;
      const err = new Error("Aborted");
      err.name = "AbortError";
      reject(err);
    });
    deferred.push({ resolve, reject, idx });
  });

  const req1 = app.loadAdminSchedule();
  app.state.admin.date = "2026-12-11";
  const req2 = app.loadAdminSchedule();

  deferred[1].resolve({
    date: "2026-12-11",
    bookings: [{ id: 2, status: "confirmed", client_name: "Вторая", start_time: "12:00", end_time: "13:00", master_name: "Анна", service_name: "Маникюр", service_price: 2000 }],
    blocks: [],
  });
  await req2;
  // Even if req1 resolves instead of aborting or rejects with AbortError, it must not overwrite req2
  await req1;

  console.log(JSON.stringify({
    abortedCount,
    scheduleDate: app.state.admin.scheduleRaw.date,
    renderedHtml: elementsById.adminBookingsList.innerHTML,
  }));
})();
"""
    payload = _run_miniapp_node(preamble, script_body, modules=("admin.js", "admin_analytics.js"))
    assert payload["abortedCount"] == 1
    assert payload["scheduleDate"] == "2026-12-11"
    assert "Вторая" in payload["renderedHtml"]
    assert "Ошибка загрузки" not in payload["renderedHtml"]


def test_miniapp_admin_renders_ignore_negative_tg_id_and_clear_empty_masters():
    preamble = """
const elementsById = {
  adminBookingsList: { innerHTML: "" },
  adminMasterStatsList: { innerHTML: "" },
  analyticsRevenue: { textContent: "" },
  analyticsAvgCheck: { textContent: "" },
  analyticsCompleted: { textContent: "" },
  analyticsOccupancy: { textContent: "" },
  blockMasterSelect: { innerHTML: '<option value="9">Устаревший мастер</option>', value: "9" },
  adminMasterFilterSelect: { innerHTML: '<option value="9">Устаревший мастер</option>', options: [{ value: "all" }], value: "9" },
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
  app.state.admin.date = "2026-12-10";
  app.state.masters = [];
  app.apiRequest = async () => ({
    date: "2026-12-10",
    bookings: [
      { id: 10, status: "confirmed", client_telegram_id: -555, client_name: "Гость", start_time: "10:00", end_time: "11:00", master_name: "Анна", service_name: "Маникюр", service_price: 2000 },
      { id: 11, status: "confirmed", client_telegram_id: 987654, client_name: "Клиент", start_time: "11:00", end_time: "12:00", master_name: "Анна", service_name: "Маникюр", service_price: 2000 },
    ],
    blocks: [],
  });

  await app.loadAdminSchedule();

  console.log(JSON.stringify({
    bookingsHtml: elementsById.adminBookingsList.innerHTML,
    blockSelectHtml: elementsById.blockMasterSelect.innerHTML,
    filterSelectHtml: elementsById.adminMasterFilterSelect.innerHTML,
  }));
})();
"""
    payload = _run_miniapp_node(preamble, script_body, modules=("admin.js", "admin_analytics.js"))
    assert "tg://user?id=-555" not in payload["bookingsHtml"]
    assert "tg://user?id=987654" in payload["bookingsHtml"]
    assert "Устаревший мастер" not in payload["blockSelectHtml"]
    assert "Устаревший мастер" not in payload["filterSelectHtml"]
    assert '<option value="0">Все мастера студии</option>' in payload["blockSelectHtml"]


def test_miniapp_admin_timezone_init_and_back_button_sync():
    preamble = """
const backEvents = [];
const elementsById = {
  adminDateInput: { value: "" },
  adminBookingsList: { innerHTML: "" },
};
globalThis.window = {
  location: { pathname: "/miniapp/", search: "", hash: "" },
  addEventListener() {},
  scrollTo() {},
  Telegram: {
    WebApp: {
      ready() {},
      expand() {},
      initData: "",
      BackButton: {
        show() { backEvents.push("show"); },
        hide() { backEvents.push("hide"); },
        onClick() {},
      },
    },
  },
};
globalThis.document = {
  getElementById(id) { return elementsById[id] || null; },
  querySelectorAll() { return []; },
  addEventListener() {},
};
"""
    script_body = """
(async () => {
  const initialAdminDateBeforeSalonLoad = app.state.admin.date;
  app.elements.tabBook = { classList: { toggle() {} } };
  app.elements.tabBookings = { classList: { toggle() {} } };
  app.elements.tabAdmin = { classList: { toggle() {} } };
  app.elements.servicesList = { innerHTML: "" };
  app.elements.categoryFilters = { innerHTML: "", querySelectorAll: () => [] };
  app.apiRequest = async (path) => {
    if (path === "/api/salon") {
      return { salon: { timezone: "Asia/Vladivostok" }, booking_rules: { horizon_days: 14 } };
    }
    return [];
  };

  await app.loadInitialData();
  const initializedAdminDate = app.state.admin.date;
  const expectedVladivostokDate = getLocalDateString(new Date(), "Asia/Vladivostok");

  app.state.activeTab = "book";
  app.state.client.currentStep = 3;
  app.syncBackButton();
  app.loadMyBookings = async () => {};
  await app.showTab("my_bookings");
  await app.showTab("book");

  console.log(JSON.stringify({
    initialAdminDateBeforeSalonLoad,
    initializedAdminDate,
    expectedVladivostokDate,
    adminDateInputValue: elementsById.adminDateInput.value,
    backEvents,
  }));
})();
"""
    payload = _run_miniapp_node(preamble, script_body, modules=("client_booking.js", "client_bookings.js"))
    assert payload["initialAdminDateBeforeSalonLoad"] is None
    assert payload["initializedAdminDate"] == payload["expectedVladivostokDate"]
    assert payload["adminDateInputValue"] == payload["expectedVladivostokDate"]
    assert payload["backEvents"] == ["show", "hide", "show"]


def test_miniapp_admin_analytics_hours_master_initial_and_clear_description():
    preamble = """
const elementsById = {
  adminMastersCatalogList: { innerHTML: "" },
  adminMasterStatsList: { innerHTML: "" },
  analyticsRevenue: { textContent: "" },
  analyticsAvgCheck: { textContent: "" },
  analyticsCompleted: { textContent: "" },
  analyticsOccupancy: { textContent: "" },
  adminServiceModal: { classList: { remove() {}, add() {} } },
  editServiceId: { value: "15" },
  serviceCatInput: { value: "Маникюр" },
  serviceNameInput: { value: "Френч" },
  serviceDescInput: { value: "" },
  serviceDurationInput: { value: "60" },
  servicePriceInput: { value: "2500" },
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
  const requests = [];
  app.apiRequest = async (path, opts) => {
    requests.push({ path, method: opts?.method, body: opts?.body ? JSON.parse(opts.body) : null });
    if (path === "/api/admin/masters") {
      return [{ id: 1, full_name: "<Анна>", specialization: "Топ-мастер", experience_years: 4, is_active: true }];
    }
    return [];
  };
  await app.loadAdminMasters();

  app.state.masters = [{ id: 1, full_name: "<Анна>", is_active: true }];
  app.state.salonInfo = { booking_rules: { work_start_hour: 9, work_end_hour: 19 } };
  app.state.admin.scheduleRaw = {
    stats: { completed: 1, confirmed: 1, revenue: 5000, avg_check: 2500 },
    bookings: [
      { id: 1, master_id: 1, status: "completed", service_price: 2500 },
      { id: 2, master_id: 1, status: "confirmed", service_price: 2500 },
    ],
  };
  app.renderAdminAnalytics();

  app.showToast = () => {};
  app.renderAdminServicesCatalog = () => {};
  app.renderClientBookingCatalog = () => {};

  await app.submitServiceForm();

  console.log(JSON.stringify({
    mastersHtml: elementsById.adminMastersCatalogList.innerHTML,
    occupancyText: elementsById.analyticsOccupancy.textContent,
    putRequest: requests.find((r) => r.method === "PUT"),
  }));
})();
"""
    payload = _run_miniapp_node(
        preamble,
        script_body,
        modules=("client_booking.js", "admin_masters.js", "admin_analytics.js", "admin_services.js"),
    )
    assert re.search(r'<div class="avatar-letter"[^>]*>\s*&lt;\s*</div>', payload["mastersHtml"])
    assert not re.search(r'<div class="avatar-letter"[^>]*>\s*&amp;\s*</div>', payload["mastersHtml"])
    # 2 active/completed bookings out of 1 master * (19 - 9 = 10 slots) = 20%
    assert payload["occupancyText"] == "20%"
    assert payload["putRequest"]["path"] == "/api/admin/services/15"
    assert payload["putRequest"]["body"]["clear_description"] is True
    assert payload["putRequest"]["body"]["description"] is None


def test_miniapp_admin_hides_confirm_button_for_awaiting_client_choice():
    preamble = """
const elementsById = {
  adminBookingsList: { innerHTML: "" },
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
app.state.admin.statusFilter = "all";
app.state.admin.masterFilter = "all";
app.state.admin.searchQuery = "";
app.state.admin.scheduleRaw = {
  bookings: [
    { id: 101, status: "awaiting_client_choice", client_name: "Алина", start_time: "10:00", end_time: "11:00", master_id: 1, master_name: "Анна", service_name: "Маникюр", service_price: 2000 },
    { id: 102, status: "pending", client_name: "Мария", start_time: "12:00", end_time: "13:00", master_id: 1, master_name: "Анна", service_name: "Педикюр", service_price: 2500 },
  ],
};
app.renderAdminBookings();
console.log(JSON.stringify({ html: elementsById.adminBookingsList.innerHTML }));
"""
    payload = _run_miniapp_node(preamble, script_body, modules=("admin.js",))
    html = payload["html"]
    assert "adminConfirmBooking(101" not in html
    assert "adminCancelBooking(101" in html
    assert "adminConfirmBooking(102" in html
    assert "adminCancelBooking(102" in html


def test_miniapp_admin_analytics_computes_occupancy_by_booking_duration():
    preamble = """
const elementsById = {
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
  getElementById(id) { return elementsById[id] || null; },
  querySelectorAll() { return []; },
  addEventListener() {},
};
"""
    script_body = """
app.state.masters = [{ id: 1, full_name: "Анна", is_active: true }];
app.state.salonInfo = { booking_rules: { work_start_hour: 10, work_end_hour: 12 } };

app.state.admin.scheduleRaw = {
  stats: { completed: 1, confirmed: 0, revenue: 3000, avg_check: 3000 },
  bookings: [
    { id: 1, master_id: 1, status: "completed", start_time: "10:00", end_time: "12:00", service_price: 3000 },
  ],
};
app.renderAdminAnalytics();
const fullTwoHourDay = elementsById.analyticsOccupancy.textContent;

app.state.admin.scheduleRaw = {
  stats: { completed: 2, confirmed: 0, revenue: 2000, avg_check: 1000 },
  bookings: [
    { id: 2, master_id: 1, status: "completed", start_time: "10:00", end_time: "10:30", service_price: 1000 },
    { id: 3, master_id: 1, status: "completed", start_time: "11:00", end_time: "11:30", service_price: 1000 },
  ],
};
app.renderAdminAnalytics();
const twoShortVisits = elementsById.analyticsOccupancy.textContent;

console.log(JSON.stringify({ fullTwoHourDay, twoShortVisits }));
"""
    payload = _run_miniapp_node(preamble, script_body, modules=("admin_analytics.js",))
    assert payload["fullTwoHourDay"] == "100%"
    assert payload["twoShortVisits"] == "50%"
