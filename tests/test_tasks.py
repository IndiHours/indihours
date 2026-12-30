"""Tasks: the optional level below a project, with its own rate and billable setting."""
import csv
import io

import pytest


def page(client, url):
    resp = client.get(url)
    assert resp.status_code == 200
    return resp.get_data(as_text=True)


@pytest.fixture
def make_task(client, query):
    def make(project_id, name="Design", **fields):
        client.post(f"/projects/{project_id}/tasks/new", data={"name": name, **fields})
        return query("SELECT id FROM tasks WHERE project_id = ? AND name = ?", (project_id, name))[0]["id"]
    return make


def add_time(client, project_id, **fields):
    data = {"project_id": project_id, "entry_date": "2026-12-01", "minutes": "60", "rate": "100", **fields}
    return client.post("/entries/new", data=data, follow_redirects=True).get_data(as_text=True)


@pytest.mark.parametrize("fields, saved", [
    ({}, (None, None)), ({"rate": "$1,250.50", "billable": "0"}, (1250.5, 0)), ({"rate": "0", "billable": "1"}, (0, 1))])
def test_task_settings_are_optional(query, make_project, make_task, fields, saved):
    make_task(make_project(), **fields)
    assert query("SELECT rate, billable FROM tasks")[0][:] == saved


def test_bad_tasks_are_refused(client, query, make_project, make_task):
    pid = make_project()
    make_task(pid)
    for data in ({"name": " "}, {"name": "Design"}, {"name": "Build", "rate": "abc"}):
        client.post(f"/projects/{pid}/tasks/new", data=data)
    assert len(query("SELECT * FROM tasks")) == 1
    make_task(make_project(project="App"))  # the same name in another project is fine
    assert len(query("SELECT * FROM tasks")) == 2
    assert client.post("/projects/99/tasks/new", data={"name": "X"}).status_code == 404


@pytest.mark.parametrize("fields, expected", [
    ({}, (100, 1)), ({"rate": "150"}, (150, 1)), ({"billable": "0"}, (100, 0)), ({"rate": "0"}, (0, 1))])
def test_timer_uses_the_tasks_settings_or_the_projects(client, query, make_project, make_task, fields, expected):
    pid = make_project()
    task = make_task(pid, **fields)
    client.post("/timer/start", data={"project_id": pid, "task_id": task})
    assert "Website / Design" in page(client, "/")
    client.post("/timer/pause")
    client.post("/timer/resume")
    client.post("/timer/stop")
    assert query("SELECT rate, billable, task_id FROM entries")[0][:] == (*expected, task)


def test_task_must_belong_to_the_project(client, query, make_project, make_task):
    web, other = make_project(), make_project(project="App")
    task = make_task(other)
    for bad in (task, "abc", 99):
        client.post("/timer/start", data={"project_id": web, "task_id": bad})
        assert "isn&#39;t part of the project" in add_time(client, web, task_id=bad)
    assert query("SELECT * FROM timer") == [] and query("SELECT * FROM entries") == []


def test_entry_can_gain_change_and_lose_its_task(client, query, make_project, make_task):
    pid = make_project()
    first, second = make_task(pid), make_task(pid, "Build", billable="0")
    add_time(client, pid, billable="1")
    for task in (first, second, ""):
        client.post("/entries/1/edit", data={"project_id": pid, "task_id": task, "entry_date": "2026-12-01",
                                             "minutes": "60", "rate": "100"})
        row = query("SELECT task_id, billable FROM entries")[0]
        assert row["task_id"] == (task or None) and row["billable"] == 1  # an edit keeps the billable setting


def test_changing_a_task_does_not_rewrite_past_entries(client, query, make_project, make_task):
    pid = make_project()
    task = make_task(pid, rate="150")
    client.post("/timer/start", data={"project_id": pid, "task_id": task})
    client.post("/timer/stop")
    client.post(f"/tasks/{task}/edit", data={"name": "Design work", "rate": "", "billable": "0", "active": "1"})
    assert query("SELECT name, rate, billable, active FROM tasks")[0][:] == ("Design work", None, 0, 1)
    assert query("SELECT rate, billable FROM entries")[0][:] == (150, 1)


def test_archived_task_leaves_the_pickers_but_not_its_entries(client, make_project, make_task):
    pid = make_project()
    task = make_task(pid)
    assert "task-select" in page(client, "/")
    add_time(client, pid, task_id=task)
    client.post(f"/tasks/{task}/edit", data={"name": "Design"})
    assert 'class="task-select"' not in page(client, "/")
    assert "/ Design" in page(client, "/entries?month=all")
    assert f'<option value="{task}" data-rate="100.00" data-billable="1" selected>Design (archived)' in page(client, "/entries/1/edit")


def test_no_task_picker_until_there_are_tasks(client, make_project):
    make_project()
    assert 'class="task-select"' not in page(client, "/")


@pytest.mark.parametrize("use", ["entry", "timer", "product", None])
def test_only_unused_tasks_can_be_deleted(client, query, make_project, make_task, use):
    pid = make_project()
    task = make_task(pid)
    if use == "entry":
        add_time(client, pid, task_id=task)
    elif use == "timer":
        client.post("/timer/start", data={"project_id": pid, "task_id": task})
    elif use == "product":
        client.post("/products/new", data={"for": f"t{task}", "product_date": "2026-12-01", "name": "Report",
                                           "quantity": "1", "rate": "5"})
    assert ("Delete Design" in page(client, f"/projects/{pid}/edit")) == (use is None)
    client.post(f"/tasks/{task}/delete")
    assert len(query("SELECT * FROM tasks")) == (1 if use else 0)


def test_deleting_an_unused_project_deletes_its_tasks(client, query, make_project, make_task):
    pid = make_project()
    make_task(pid)
    client.post(f"/projects/{pid}/delete")
    assert query("SELECT * FROM projects") == [] and query("SELECT * FROM tasks") == []


def test_reports_break_projects_down_by_task(client, make_project, make_task):
    pid = make_project()
    design, build = make_task(pid), make_task(pid, "Build")
    add_time(client, make_project(project="App"))
    add_time(client, pid)
    add_time(client, pid, task_id=design, minutes="30")
    add_time(client, pid, task_id=design, minutes="30")
    add_time(client, pid, task_id=build, billable="0")
    text = page(client, "/reports?mode=year&year=2026")
    table = text[text.index("Client / project / task"):]
    assert table.index("App") < table.index("Website") < table.index("Build") < table.index("Design") < table.index("No task")
    assert table.count("No task") == 1  # App has no tasks, so it isn't broken down
    rows = list(csv.DictReader(io.StringIO(page(client, "/reports.csv?mode=year&year=2026&kind=summary"))))
    assert [(r["project"], r["task"], r["minutes"], r["amount"]) for r in rows] == [
        ("App", "", "60", "100.00"), ("Website", "Build", "60", "0.00"), ("Website", "Design", "60", "100.00"),
        ("Website", "", "60", "100.00"), ("", "", "240", "300.00")]
    rows = list(csv.DictReader(io.StringIO(page(client, "/reports.csv?mode=year&year=2026&kind=entries"))))
    assert sorted(r["task"] for r in rows) == ["", "", "Build", "Design", "Design"]
