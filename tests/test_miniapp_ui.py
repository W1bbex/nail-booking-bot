import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

MINIAPP_DIR = Path(__file__).resolve().parents[1] / "miniapp"
CORE_SCRIPTS = ("date_utils.js", "api_client.js")
ALL_MODULES = (
    "client_catalog.js",
    "client_slots.js",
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

    ordered_modules = list(modules)
    if "client_booking.js" in ordered_modules:
        for dep_name in ("client_catalog.js", "client_slots.js"):
            if dep_name not in ordered_modules and (MINIAPP_DIR / dep_name).is_file():
                idx = ordered_modules.index("client_booking.js")
                ordered_modules.insert(idx, dep_name)

    core_js = "\n".join((MINIAPP_DIR / name).read_text(encoding="utf-8") for name in CORE_SCRIPTS)
    app_js = (MINIAPP_DIR / "app.js").read_text(encoding="utf-8")
    app_core = app_js.split("// Start application on DOM content loaded", 1)[0]
    module_js = "\n".join(
        (MINIAPP_DIR / name).read_text(encoding="utf-8")
        for name in ordered_modules
        if name not in CORE_SCRIPTS and (MINIAPP_DIR / name).is_file()
    )
    full_script = f"{preamble}\n{core_js}\n{app_core}\n{module_js}\n{script_body}"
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
    local_styles = [
        href.split("?", 1)[0]
        for href in re.findall(r'<link\s+rel="stylesheet"\s+href="([^"]+)"', html)
        if not href.startswith("http")
    ]
    assert local_styles == [
        "styles/tokens.css",
        "styles/base.css",
        "styles/client.css",
        "styles/admin.css",
    ]
    for css_rel in local_styles:
        assert (MINIAPP_DIR / css_rel).is_file()
    assert not (MINIAPP_DIR / "styles.css").exists()

    local_scripts = [
        src.split("?", 1)[0]
        for src in re.findall(r'<script\s+src="([^"]+)"', html)
        if not src.startswith("http")
    ]
    for expected in (
        "date_utils.js",
        "api_client.js",
        "app.js",
        "client_catalog.js",
        "client_slots.js",
        "client_booking.js",
        "client_bookings.js",
        "admin_services.js",
        "admin_masters.js",
        "admin_analytics.js",
        "admin_studio.js",
    ):
        assert expected in local_scripts
        assert (MINIAPP_DIR / expected).is_file()
    assert local_scripts.index("date_utils.js") < local_scripts.index("app.js")
    assert local_scripts.index("api_client.js") < local_scripts.index("app.js")
    assert (
        local_scripts.index("client_catalog.js")
        < local_scripts.index("client_slots.js")
        < local_scripts.index("client_booking.js")
    )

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


def test_miniapp_admin_analytics_accounts_for_blocked_intervals_and_deactivated_masters():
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
app.state.salonInfo = { booking_rules: { work_start_hour: 10, work_end_hour: 12 } };
app.state.masters = [{ id: 1, full_name: "Анна", is_active: true }];
app.state.admin.scheduleRaw = {
  stats: { completed: 0, confirmed: 1, revenue: 2000, avg_check: 2000 },
  bookings: [
    { id: 1, master_id: 1, status: "confirmed", start_time: "10:00", end_time: "11:00", service_price: 2000 },
  ],
  blocked_intervals: [
    { id: 10, master_id: 1, start_time: "11:00", end_time: "12:00", reason: "Обед" },
  ],
};
app.renderAdminAnalytics();
const fullAvailableAfterBreak = elementsById.analyticsOccupancy.textContent;

app.state.salonInfo = { booking_rules: { work_start_hour: 10, work_end_hour: 14 } };
app.state.admin.scheduleRaw = {
  stats: { completed: 1, confirmed: 0, revenue: 1500, avg_check: 1500 },
  bookings: [
    { id: 2, master_id: 1, status: "completed", start_time: "12:00", end_time: "13:00", service_price: 1500 },
  ],
  blocked_intervals: [
    { id: 11, master_id: 1, start_time: "09:00", end_time: "11:00", reason: "Утро" },
    { id: 12, master_id: 1, start_time: "10:30", end_time: "12:00", reason: "Перерыв" },
  ],
};
app.renderAdminAnalytics();
const overlappingClampedBreaks = elementsById.analyticsOccupancy.textContent;

app.state.salonInfo = { booking_rules: { work_start_hour: 10, work_end_hour: 12 } };
app.state.masters = [];
app.state.admin.scheduleRaw = {
  stats: { completed: 1, confirmed: 0, revenue: 2500, avg_check: 2500 },
  bookings: [
    { id: 3, master_id: 7, master_name: "Скрытый мастер", status: "completed", start_time: "10:00", end_time: "11:00", service_price: 2500 },
  ],
  blocked_intervals: [],
};
app.renderAdminAnalytics();
const deactivatedWithoutBreaks = elementsById.analyticsOccupancy.textContent;

app.state.admin.scheduleRaw.blocked_intervals = [
  { id: 13, master_id: 7, start_time: "11:00", end_time: "12:00", reason: "Перерыв" },
];
app.renderAdminAnalytics();
const deactivatedWithBreak = elementsById.analyticsOccupancy.textContent;

console.log(JSON.stringify({
  fullAvailableAfterBreak,
  overlappingClampedBreaks,
  deactivatedWithoutBreaks,
  deactivatedWithBreak,
}));
"""
    payload = _run_miniapp_node(preamble, script_body, modules=("admin_analytics.js",))
    assert payload["fullAvailableAfterBreak"] == "100%"
    assert payload["overlappingClampedBreaks"] == "50%"
    assert payload["deactivatedWithoutBreaks"] == "50%"
    assert payload["deactivatedWithBreak"] == "100%"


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
