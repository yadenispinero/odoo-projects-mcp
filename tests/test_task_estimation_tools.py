import datetime
import pytest

from odoo_mcp.auth import MCPUser, current_mcp_user
from odoo_mcp.config import OdooInstance
from odoo_mcp.server import create_server, _PRIORITY_LABELS_CACHE


def tools_for(server):
    return {tool.name: tool.fn for tool in server._tool_manager.list_tools()}


def task_editor():
    return MCPUser("editor", "digest", frozenset({"task_editor"}), frozenset({"demo"}))


def task_full():
    # viewer can read/search tasks; task_editor can write them.
    return MCPUser("full", "digest", frozenset({"viewer", "task_editor"}), frozenset({"demo"}))


# Odoo 19 selection; Odoo 18 and earlier only have "0" and "1".
PRIORITY_19 = {"type": "selection", "selection": [
    ["0", "Low priority"], ["1", "Medium priority"], ["2", "High priority"], ["3", "Urgent"]]}
PRIORITY_18 = {"type": "selection", "selection": [["0", "Low"], ["1", "High"]]}

# Instances created by target(), newest last, so tests can inspect the last call.
CREATED: list["FakeOdoo"] = []
# Every write across all instances in the current test, newest last.
WRITES: list[tuple[int, dict]] = []
# A single shared task store, so writes in one call are visible to the next
# (each target() call builds a new backend, but Odoo uses one database).
SHARED_TASKS: dict[int, dict] = {78: {"id": 78, "name": "Task", "allocated_hours": None,
                                      "effective_hours": None, "remaining_hours": None, "priority": "0"}}


# Base task fields the fake does not list in fields_metadata but that always exist.
BASE_ONLY = {"project_id", "description", "user_ids", "date_deadline", "stage_id", "active", "state", "parent_id"}


class FakeOdoo:
    """Minimal project.task backend that records calls, like the other task tests."""

    fields_metadata = {
        "id": {"type": "integer"}, "name": {"type": "char"},
        "allocated_hours": {"type": "float"}, "effective_hours": {"type": "float"},
        "remaining_hours": {"type": "float"}, "priority": PRIORITY_19,
    }

    def __init__(self, instance, company=None):
        self.instance = instance
        self.company = company
        self.fields_metadata = dict(self.fields_metadata)
        CREATED.append(self)
        self.tasks = SHARED_TASKS

    async def fields_get(self, model, attributes=None):
        return self.fields_metadata

    async def read(self, model, record_id, fields, context=None):
        self._last_fields = fields
        missing = [f for f in fields if f not in self.fields_metadata and f not in BASE_ONLY]
        assert not missing, f"Odoo would fail on unknown fields {missing}"
        row = self.tasks.get(record_id, {"id": record_id})
        return {f: row.get(f) for f in fields}

    async def search_read(self, model, domain, fields, limit, order="id desc", offset=0, context=None):
        self._last_domain = domain
        self._last_fields = fields
        return [dict(self.tasks[78])]

    async def create(self, model, values):
        self._created_values = values
        return 200

    async def write(self, model, record_id, values):
        WRITES.append((record_id, dict(values)))
        self.tasks.setdefault(record_id, {"id": record_id}).update(values)
        return True

    async def close(self):
        pass


@pytest.fixture
def tools(monkeypatch):
    CREATED.clear()
    WRITES.clear()
    _PRIORITY_LABELS_CACHE.clear()
    SHARED_TASKS.clear()
    SHARED_TASKS.update({78: {"id": 78, "name": "Task", "allocated_hours": None,
                              "effective_hours": None, "remaining_hours": None, "priority": "0"}})
    FakeOdoo.fields_metadata = {
        "id": {"type": "integer"}, "name": {"type": "char"},
        "allocated_hours": {"type": "float"}, "effective_hours": {"type": "float"},
        "remaining_hours": {"type": "float"}, "priority": PRIORITY_19,
    }
    monkeypatch.setattr("odoo_mcp.server.OdooJson2", FakeOdoo)
    return tools_for(create_server({"demo": OdooInstance("demo", "https://odoo.example.test")}))


@pytest.fixture(autouse=True)
def editor(tools):
    # current_user_directory defaults to None, so the in-session identity is used.
    reset = current_mcp_user.set(task_full())
    try:
        yield
    finally:
        current_mcp_user.reset(reset)


def latest():
    return CREATED[-1]


class _TodayDate(datetime.date):
    _today = datetime.date(2025, 6, 1)

    @classmethod
    def today(cls):
        return cls._today


@pytest.mark.asyncio
async def test_update_task_writes_hours_and_priority(tools):
    result = await tools["update_task"](instance="demo", task_id=78, allocated_hours=3, priority="0", ctx=None)
    assert result == {"updated": True}
    assert WRITES[-1] == (78, {"allocated_hours": 3.0, "priority": "0"})


@pytest.mark.asyncio
async def test_get_task_returns_estimation_fields(tools):
    await tools["update_task"](instance="demo", task_id=78, allocated_hours=2.5, priority="1", ctx=None)
    task = await tools["get_task"](instance="demo", task_id=78, ctx=None)
    assert task["allocated_hours"] == 2.5
    assert task["priority"] == "1"
    assert {"effective_hours", "remaining_hours"} <= set(task)


@pytest.mark.asyncio
async def test_update_task_rejects_bad_priority_without_writing(tools):
    with pytest.raises(ValueError, match="not offered"):
        await tools["update_task"](instance="demo", task_id=78, allocated_hours=3, priority="4", ctx=None)
    with pytest.raises(ValueError, match="selection key"):
        await tools["update_task"](instance="demo", task_id=78, priority="high", ctx=None)
    assert WRITES == []


@pytest.mark.asyncio
async def test_priority_follows_instance_selection(tools):
    # Odoo 19 offers urgent ("3"); an int is accepted as its key.
    await tools["update_task"](instance="demo", task_id=78, priority=3, ctx=None)
    assert WRITES[-1] == (78, {"priority": "3"})
    # Odoo 18 only has "0"/"1".
    FakeOdoo.fields_metadata = dict(FakeOdoo.fields_metadata, priority=PRIORITY_18)
    with pytest.raises(ValueError, match="not offered"):
        await tools["update_task"](instance="demo", task_id=78, priority="2", ctx=None)
    with pytest.raises(ValueError, match="not offered"):
        await tools["create_task"](instance="demo", name="X", project_id=5, priority="3", ctx=None)
    assert len(WRITES) == 1


@pytest.mark.asyncio
async def test_create_task_reports_missing_allocated_hours_without_creating(tools):
    FakeOdoo.fields_metadata = {"id": {"type": "integer"}, "name": {"type": "char"},
                                "priority": PRIORITY_18}
    with pytest.raises(ValueError, match="planned_hours"):
        await tools["create_task"](instance="demo", name="X", project_id=5, allocated_hours=2, ctx=None)
    assert not hasattr(latest(), "_created_values")


@pytest.mark.asyncio
async def test_reads_skip_hour_fields_missing_without_timesheets(tools):
    FakeOdoo.fields_metadata = {"id": {"type": "integer"}, "name": {"type": "char"},
                                "allocated_hours": {"type": "float"}, "priority": PRIORITY_19}
    task = await tools["get_task"](instance="demo", task_id=78, ctx=None)
    assert "allocated_hours" in task and "effective_hours" not in task
    await tools["search_tasks"](instance="demo", ctx=None)
    assert "effective_hours" not in latest()._last_fields


@pytest.mark.asyncio
async def test_hours_reject_nan_and_booleans(tools):
    for bad in (float("nan"), True):
        with pytest.raises(ValueError, match="finite number"):
            await tools["update_task"](instance="demo", task_id=78, allocated_hours=bad, ctx=None)
    assert WRITES == []


@pytest.mark.asyncio
async def test_viewer_cannot_update_task(tools):
    reset = current_mcp_user.set(MCPUser("v", "digest", frozenset({"viewer"}), frozenset({"demo"})))
    try:
        with pytest.raises(PermissionError):
            await tools["update_task"](instance="demo", task_id=78, priority="1", ctx=None)
    finally:
        current_mcp_user.reset(reset)
    assert WRITES == []


@pytest.mark.asyncio
async def test_update_task_rejects_negative_hours(tools):
    with pytest.raises(ValueError, match="allocated_hours must be non-negative"):
        await tools["update_task"](instance="demo", task_id=78, allocated_hours=-1, ctx=None)
    assert WRITES == []


@pytest.mark.asyncio
async def test_update_task_allows_zero_hours(tools):
    await tools["update_task"](instance="demo", task_id=78, allocated_hours=0, ctx=None)
    assert WRITES[-1] == (78, {"allocated_hours": 0.0})


@pytest.mark.asyncio
async def test_create_task_accepts_hours_and_priority(tools):
    result = await tools["create_task"](instance="demo", name="New", project_id=5, allocated_hours=4, priority="1", ctx=None)
    assert result == {"task_id": 200}
    assert latest()._created_values["allocated_hours"] == 4
    assert latest()._created_values["priority"] == "1"


@pytest.mark.asyncio
async def test_search_tasks_without_description_drops_field(tools):
    await tools["search_tasks"](instance="demo", project_id=38, include_description=False, ctx=None)
    assert "description" not in latest()._last_fields
    assert "allocated_hours" in latest()._last_fields


@pytest.mark.asyncio
async def test_search_tasks_with_description_keeps_field(tools):
    await tools["search_tasks"](instance="demo", project_id=38, include_description=True, ctx=None)
    assert "description" in latest()._last_fields


@pytest.mark.asyncio
async def test_search_tasks_overdue_only_filters_domain(tools, monkeypatch):
    monkeypatch.setattr("odoo_mcp.server.date", _TodayDate)
    await tools["search_tasks"](instance="demo", project_id=38, overdue_only=True, ctx=None)
    assert ["date_deadline", "<", "2025-06-01"] in latest()._last_domain
    assert ["state", "not in", ["1_done", "1_canceled"]] in latest()._last_domain


@pytest.mark.asyncio
async def test_update_task_reports_missing_allocated_hours_field(tools):
    FakeOdoo.fields_metadata = {
        "id": {"type": "integer"}, "name": {"type": "char"}, "priority": PRIORITY_18,
    }
    with pytest.raises(ValueError, match="allocated_hours"):
        await tools["update_task"](instance="demo", task_id=78, allocated_hours=3, ctx=None)
    assert WRITES == []


@pytest.mark.asyncio
async def test_get_task_returns_priority_label(tools):
    # Acceptance: priority="3" -> priority_label "Urgent".
    await tools["update_task"](instance="demo", task_id=78, priority="3", ctx=None)
    task = await tools["get_task"](instance="demo", task_id=78, ctx=None)
    assert task["priority"] == "3"
    assert task["priority_label"] == "Urgent"


@pytest.mark.asyncio
async def test_priority_label_follows_instance_labels(tools):
    # The label comes from Odoo's selection, not from the tool.
    await tools["update_task"](instance="demo", task_id=78, priority="2", ctx=None)
    task = await tools["get_task"](instance="demo", task_id=78, ctx=None)
    assert task["priority"] == "2"
    assert task["priority_label"] == "High priority"
    # Rekey the instance's selection; the label tracks it.
    FakeOdoo.fields_metadata = dict(FakeOdoo.fields_metadata,
                                    priority={"type": "selection", "selection": [["1", "Starred"]]})
    _PRIORITY_LABELS_CACHE.clear()
    await tools["update_task"](instance="demo", task_id=78, priority="1", ctx=None)
    task = await tools["get_task"](instance="demo", task_id=78, ctx=None)
    assert task["priority_label"] == "Starred"


@pytest.mark.asyncio
async def test_priority_rejected_lists_valid_values_with_labels(tools):
    with pytest.raises(ValueError, match="not offered") as exc:
        await tools["update_task"](instance="demo", task_id=78, priority="4", ctx=None)
    message = str(exc.value)
    for label in ("Low priority", "Medium priority", "High priority", "Urgent"):
        assert label in message
    assert "Nothing was written" in message
    assert WRITES == []


@pytest.mark.asyncio
async def test_search_tasks_returns_priority_label(tools):
    await tools["update_task"](instance="demo", task_id=78, priority="3", ctx=None)
    rows = await tools["search_tasks"](instance="demo", ctx=None)
    assert rows[0]["priority"] == "3"
    assert rows[0]["priority_label"] == "Urgent"


@pytest.mark.asyncio
async def test_priority_label_cached_across_calls(tools):
    # The session cache lets reads and writes share one fields_get lookup.
    await tools["update_task"](instance="demo", task_id=78, priority="1", ctx=None)
    await tools["get_task"](instance="demo", task_id=78, ctx=None)
    assert _PRIORITY_LABELS_CACHE["demo"] == {
        "0": "Low priority", "1": "Medium priority", "2": "High priority", "3": "Urgent",
    }


# --- Task dependencies and recurrence (task #263) ---
# project.task recurrence selection metadata (planning/task_recurrence).
REPEAT_UNIT_SELECTION = {"type": "selection", "selection": [
    ["day", "Days"], ["week", "Weeks"], ["month", "Months"], ["year", "Years"]]}
REPEAT_TYPE_SELECTION = {"type": "selection", "selection": [
    ["forever", "Forever"], ["until", "Until"]]}
# metadata for a task instance that supports dependencies and recurrence.
TASK_DEPENDENCY_AND_RECURRENCE = {
    "id": {"type": "integer"}, "name": {"type": "char"},
    "allocated_hours": {"type": "float"}, "effective_hours": {"type": "float"},
    "remaining_hours": {"type": "float"}, "priority": PRIORITY_19,
    "depend_on_ids": {"type": "many2many"},
    "recurring_task": {"type": "boolean"}, "repeat_interval": {"type": "integer"},
    "repeat_unit": REPEAT_UNIT_SELECTION, "repeat_type": REPEAT_TYPE_SELECTION,
    "repeat_until": {"type": "date"},
}


@pytest.mark.asyncio
async def test_create_task_writes_dependencies_and_recurrence(tools):
    FakeOdoo.fields_metadata = dict(FakeOdoo.fields_metadata, **TASK_DEPENDENCY_AND_RECURRENCE)
    result = await tools["create_task"](
        instance="demo", name="Recurring", project_id=5, depend_on_ids=[10, 11], recurring_task=True,
        repeat_interval=1, repeat_unit="month", repeat_type="forever", ctx=None)
    assert result == {"task_id": 200}
    values = latest()._created_values
    # depend_on_ids uses Odoo's many2many command protocol [[6, 0, ids]].
    assert values["depend_on_ids"] == [[6, 0, [10, 11]]]
    assert values["recurring_task"] is True
    assert values["repeat_interval"] == 1
    assert values["repeat_unit"] == "month"
    assert values["repeat_type"] == "forever"


@pytest.mark.asyncio
async def test_update_task_sets_and_clears_dependencies(tools):
    FakeOdoo.fields_metadata = dict(FakeOdoo.fields_metadata, **TASK_DEPENDENCY_AND_RECURRENCE)
    await tools["update_task"](instance="demo", task_id=78, depend_on_ids=[10, 11], ctx=None)
    assert WRITES[-1] == (78, {"depend_on_ids": [[6, 0, [10, 11]]]})
    # An empty list clears all dependencies.
    await tools["update_task"](instance="demo", task_id=78, depend_on_ids=[], ctx=None)
    assert WRITES[-1] == (78, {"depend_on_ids": [[6, 0, []]]})


@pytest.mark.asyncio
async def test_update_task_accepts_forever_and_until_types(tools):
    FakeOdoo.fields_metadata = dict(FakeOdoo.fields_metadata, **TASK_DEPENDENCY_AND_RECURRENCE)
    await tools["update_task"](
        instance="demo", task_id=78, recurring_task=True, repeat_interval=2, repeat_unit="week",
        repeat_type="forever", ctx=None)
    assert WRITES[-1] == (78, {"recurring_task": True, "repeat_interval": 2,
                               "repeat_unit": "week", "repeat_type": "forever"})
    await tools["update_task"](instance="demo", task_id=78, repeat_type="until",
                               repeat_until="2026-12-31", ctx=None)
    assert WRITES[-1] == (78, {"repeat_type": "until", "repeat_until": "2026-12-31"})


@pytest.mark.asyncio
async def test_update_task_rejects_unknown_repeat_unit(tools):
    FakeOdoo.fields_metadata = dict(FakeOdoo.fields_metadata, **TASK_DEPENDENCY_AND_RECURRENCE)
    with pytest.raises(ValueError, match="repeat_unit") as exc:
        await tools["update_task"](instance="demo", task_id=78, repeat_unit="fortnight", ctx=None)
    message = str(exc.value)
    assert "not offered" in message and "Nothing was written" in message
    assert WRITES == []


@pytest.mark.asyncio
async def test_update_task_rejects_bad_recurrence_inputs(tools):
    FakeOdoo.fields_metadata = dict(FakeOdoo.fields_metadata, **TASK_DEPENDENCY_AND_RECURRENCE)
    for bad_interval in (0, -1, 1.5, "monthly", True):
        with pytest.raises(ValueError, match="repeat_interval must be a positive integer"):
            await tools["update_task"](instance="demo", task_id=78, repeat_interval=bad_interval, ctx=None)
    for bad_date in ("2026-13-01", "not-a-date", 12345):
        with pytest.raises(ValueError, match="repeat_until must use YYYY-MM-DD"):
            await tools["update_task"](instance="demo", task_id=78, repeat_until=bad_date, ctx=None)
    assert WRITES == []


@pytest.mark.asyncio
async def test_get_task_returns_dependency_and_recurrence_fields(tools):
    FakeOdoo.fields_metadata = dict(FakeOdoo.fields_metadata, **TASK_DEPENDENCY_AND_RECURRENCE)
    await tools["update_task"](
        instance="demo", task_id=78, depend_on_ids=[10], recurring_task=True, repeat_interval=1,
        repeat_unit="month", repeat_type="until", repeat_until="2026-01-01", ctx=None)
    task = await tools["get_task"](instance="demo", task_id=78, ctx=None)
    assert task["depend_on_ids"] == [[6, 0, [10]]]
    assert task["recurring_task"] is True
    assert task["repeat_interval"] == 1
    assert task["repeat_unit"] == "month"
    assert task["repeat_type"] == "until"
    assert task["repeat_until"] == "2026-01-01"


@pytest.mark.asyncio
async def test_get_task_skips_missing_recurrence_fields(tools):
    # A task instance without the dependency/recurrence modules returns none of them.
    FakeOdoo.fields_metadata = {"id": {"type": "integer"}, "name": {"type": "char"},
                                "priority": PRIORITY_19}
    task = await tools["get_task"](instance="demo", task_id=78, ctx=None)
    for field in ("depend_on_ids", "recurring_task", "repeat_interval", "repeat_unit",
                  "repeat_type", "repeat_until"):
        assert field not in task
    await tools["search_tasks"](instance="demo", ctx=None)
    assert "depend_on_ids" not in latest()._last_fields


@pytest.mark.asyncio
async def test_create_task_rejects_missing_depend_on_ids_field(tools):
    FakeOdoo.fields_metadata = {"id": {"type": "integer"}, "name": {"type": "char"},
                                "priority": PRIORITY_18}
    with pytest.raises(ValueError, match="depend_on_ids"):
        await tools["create_task"](instance="demo", name="X", project_id=5, depend_on_ids=[10], ctx=None)
    assert not hasattr(latest(), "_created_values")


@pytest.mark.asyncio
async def test_update_task_rejects_missing_recurrence_field(tools):
    # The instance has depend_on_ids but not the recurrence module.
    FakeOdoo.fields_metadata = dict(FakeOdoo.fields_metadata, depend_on_ids={"type": "many2many"})
    with pytest.raises(ValueError, match="repeat_unit"):
        await tools["update_task"](instance="demo", task_id=78, repeat_unit="month", ctx=None)
    assert WRITES == []


@pytest.mark.asyncio
async def test_update_task_rejects_negative_dependency_id(tools):
    FakeOdoo.fields_metadata = dict(FakeOdoo.fields_metadata, **TASK_DEPENDENCY_AND_RECURRENCE)
    with pytest.raises(ValueError, match="depend_on_ids must be a positive integer"):
        await tools["update_task"](instance="demo", task_id=78, depend_on_ids=[0, -1], ctx=None)
    assert WRITES == []
