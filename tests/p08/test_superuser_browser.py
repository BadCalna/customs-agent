"""Login and workbench regression: P08_BROWSER_TESTS=1 P08_BROWSER_CHANNEL=chrome
python manage.py test tests.p08.test_superuser_browser (requires Playwright).
"""
import os
import re
import unittest

from django.test import LiveServerTestCase, override_settings

from apps.accounts.models import Role
from apps.reviews.models import Confirmation, Task
from tests.p01.factories import PASSWORD, assign, make_item, make_task, make_user, make_version
from tests.p01.test_superuser_access import make_superuser


@unittest.skipUnless(os.environ.get("P08_BROWSER_TESTS") == "1", "opt-in Chromium acceptance: P08_BROWSER_TESTS=1")
@override_settings(DEBUG=False, PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class SuperuserWorkbenchBrowserTests(LiveServerTestCase):
    host = "127.0.0.1"

    @classmethod
    def _make_connections_override(cls):
        # Default test SQLite uses mode=memory&cache=shared, so live HTTP
        # threads can use separate connections to the same test database.
        # Sharing one connection races when task detail and history load in parallel.
        overrides = super()._make_connections_override()
        return {
            alias: connection
            for alias, connection in overrides.items()
            if "mode=memory&cache=shared" not in str(connection.settings_dict["NAME"])
        }

    def test_formal_login_opens_readonly_workspace_and_keeps_review_coordinates(self):
        from playwright.sync_api import expect, sync_playwright

        admin = make_superuser()
        staff = make_user("staff-only", "")
        staff.is_staff = True
        staff.save(update_fields=["is_staff"])
        operator = make_user("formal-operator", Role.OPERATOR)
        supplier = make_user("formal-supplier", Role.SUPPLIER)
        assigned = make_task(supplier, title="已分配任务")
        assign(assigned, operator, Role.OPERATOR)
        make_version(assigned, supplier)
        unassigned = make_task(supplier, title="未分配给业务员的任务")
        version = make_version(unassigned, supplier)
        query = f"?task={unassigned.pk}&version={version.pk}"

        def login(page, user):
            form = page.locator("#login-form")
            form.get_by_label("账号").fill(user.username)
            form.locator("#password").fill(PASSWORD)
            with page.expect_response(lambda response: response.url.endswith("/api/v1/auth/login")) as result:
                form.get_by_role("button", name="登录", exact=True).click()
            return result.value.status

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, channel=os.environ.get("P08_BROWSER_CHANNEL") or None)
            try:
                page = browser.new_page(viewport={"width": 390, "height": 844})
                page.goto(self.live_server_url + "/" + query + "&next=https://example.invalid/")
                expect(page).to_have_url(self.live_server_url + "/login/" + query)
                expect(page.get_by_role("link", name="前往管理后台")).to_have_attribute("href", "/admin/login/")
                self.assertEqual(login(page, staff), 403)
                expect(page.get_by_role("alert")).to_contain_text("尚未分配业务角色")
                self.assertEqual(login(page, admin), 200)
                expect(page).to_have_url(self.live_server_url + "/" + query)
                expect(page.locator("#identity")).to_have_text("超级管理员 · 超管 · 只读")
                expect(page.locator("#readonly-note")).to_be_visible()
                expect(page.locator("#task-detail").get_by_role("heading", name=unassigned.title)).to_be_visible()
                expect(page.locator("#task-list .task-button")).to_have_count(2)
                for selector in ["#upload-area", "#claim-area", "#tool-links"]:
                    expect(page.locator(selector)).to_be_hidden()
                expect(page.locator('[data-action="submit"], #decision-form, #return-form')).to_have_count(0)
                for path in ("/workbench/live/", "/uploads/"):
                    with self.subTest(path=path):
                        page.goto(self.live_server_url + path + query + "&next=https://example.invalid/")
                        expect(page).to_have_url(self.live_server_url + "/" + query)
                        expect(page.locator("#identity")).to_have_text("超级管理员 · 超管 · 只读")
                        expect(page.locator("#task-detail").get_by_role("heading", name=unassigned.title)).to_be_visible()
                        expect(page.locator("#wb-exports, #exports, #claim-panel, #upload-panel")).to_have_count(0)

                page.get_by_role("button", name="退出", exact=True).click()
                expect(page).to_have_url(self.live_server_url + "/login/")
                expect(page.locator("#login-form")).to_be_visible()
                self.assertEqual(page.request.get(self.live_server_url + "/api/v1/me").status, 401)
                self.assertEqual(login(page, operator), 200)
                expect(page.locator("#identity")).to_contain_text(f"{operator.display_name or operator.username} · 业务员")
                expect(page.locator("#readonly-note")).to_be_hidden()
                expect(page.locator("#claim-area")).to_be_visible()
                expect(page.locator("#task-list .task-button")).to_have_count(1)
                expect(page.locator("#task-list .task-button").first).to_contain_text(assigned.title)
                for name, heading in (("运行与导出", "运行与导出"), ("上传与认领", "Excel 上传与认领")):
                    with self.subTest(tool=name):
                        page.get_by_role("navigation", name="专项工具").get_by_role("link", name=name).click()
                        expect(page.get_by_role("heading", name=heading, exact=True)).to_be_visible()
                        if name == "上传与认领":
                            expect(page.locator("#claim-panel")).to_be_visible()
                        page.get_by_role("link", name="返回作业台").click()
                        expect(page.locator("#claim-area")).to_be_visible()
            finally:
                browser.close()

    def test_readonly_superuser_can_sign_in_through_either_specialized_entry(self):
        from playwright.sync_api import expect, sync_playwright

        admin = make_superuser()
        task = make_task(make_user("legacy-supplier", Role.SUPPLIER), title="旧入口关联任务")
        version = make_version(task, task.supplier)
        other_task = make_task(task.supplier, title="重复参数不应打开的任务")
        other_version = make_version(other_task, task.supplier)
        query = f"?task={task.pk}&version={version.pk}"
        duplicate_query = query + f"&task={other_task.pk}&version={other_version.pk}&next=https://example.invalid/"

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, channel=os.environ.get("P08_BROWSER_CHANNEL") or None)
            try:
                page = browser.new_page()
                for path, form_id in (("/workbench/live/", "#wb-login"), ("/uploads/", "#login")):
                    with self.subTest(path=path):
                        page.goto(self.live_server_url + path + duplicate_query)
                        page.wait_for_load_state("networkidle")
                        form = page.locator(form_id)
                        form.get_by_label("账号").fill(admin.username)
                        form.get_by_label("密码").fill(PASSWORD)
                        form.get_by_role("button", name="登录", exact=True).click()
                        expect(page).to_have_url(self.live_server_url + "/" + query)
                        expect(page.locator("#identity")).to_have_text("超级管理员 · 超管 · 只读")
                        expect(page.locator("#task-detail").get_by_role("heading", name=task.title)).to_be_visible()
                        expect(page.locator("#tool-links")).to_be_hidden()
                        page.get_by_role("button", name="退出", exact=True).click()
                        expect(page).to_have_url(self.live_server_url + "/login/")
            finally:
                browser.close()

    def test_unassigned_superuser_can_browse_all_tasks_but_cannot_edit(self):
        from playwright.sync_api import expect, sync_playwright

        load_timeout = 15_000

        admin = make_superuser()
        operator = make_user("review-operator", Role.OPERATOR)
        supplier_a = make_user("review-supplier-a", Role.SUPPLIER)
        supplier_b = make_user("review-supplier-b", Role.SUPPLIER)
        task_a = make_task(supplier_a, title="可确认任务甲", stage=Task.Stage.AWAITING_CONFIRMATION)
        task_b = make_task(supplier_b, title="未分派任务乙")
        assign(task_a, operator, Role.OPERATOR)
        old_version = make_version(task_a, supplier_a, filename="历史合同.xlsx")
        current_version = make_version(task_a, supplier_a, number=2)
        make_item(old_version, name="历史商品甲")
        current_item = make_item(current_version, name="当前商品甲")
        confirmed_item = make_item(current_version, row=9, name="已确认商品甲")
        Confirmation.objects.create(
            item=confirmed_item, revision=confirmed_item.revision,
            confirmed_hs=confirmed_item.supplier_hs_raw, created_by=operator,
        )
        make_item(make_version(task_b, supplier_b), name="未分派商品乙")
        self.assertFalse(admin.task_assignments.exists())

        url = self.live_server_url + "/workbench/"
        readonly_list = url + "#/readonly/tasks"
        rows = '[data-act="open-task"]'
        writes = (
            '[data-act="confirm-code"], [data-act="live-edit-code"], [data-act="open-submit"], '
            '[data-act="live-open-decision"], [data-act="open-upload"], [data-act="reprecheck"]'
        )

        def login(page, user, route=""):
            page.goto(url + route)
            form = page.locator("#live-login-form")
            form.locator('[name="username"]').fill(user.username)
            form.locator('[name="password"]').fill(PASSWORD)
            with page.expect_response(lambda response: response.url.endswith("/api/v1/auth/login")) as result:
                form.get_by_role("button", name="登录").click()
            self.assertEqual(result.value.status, 200)
            return result.value.json()

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, channel=os.environ.get("P08_BROWSER_CHANNEL") or None)
            try:
                page = browser.new_page()
                errors, business_writes, task_reads = [], [], []

                def track_request(request):
                    if request.method == "GET" and "/api/v1/tasks/" in request.url:
                        task_reads.append(request.url)
                    if request.method not in {"GET", "HEAD", "OPTIONS"} and "/api/v1/" in request.url:
                        if "/api/v1/auth/" not in request.url:
                            business_writes.append(request.url)

                page.on("request", track_request)
                page.on("pageerror", lambda error: errors.append(str(error)))
                session = login(page, admin)
                self.assertEqual(session["role"], "")
                self.assertIs(session["is_readonly"], True)
                expect(page).to_have_url(readonly_list)
                expect(page.get_by_role("heading", name="全部审核任务")).to_be_visible(timeout=load_timeout)
                expect(page.get_by_text("超管 · 只读", exact=True)).to_be_visible()
                expect(page.get_by_role("link", name="站内消息")).to_have_count(0)
                expect(page.locator(rows)).to_have_count(2)
                expect(page.locator(rows).filter(has_text=task_b.title)).to_be_visible()
                expect(page.locator(writes)).to_have_count(0)
                self.assertEqual(task_reads, [], "list must not load every task's detail and history")

                page.locator(rows).filter(has_text=task_b.title).click()
                try:
                    expect(page.get_by_role("heading", name="未分派商品乙")).to_be_visible(timeout=load_timeout)
                except AssertionError as exc:
                    raise AssertionError(f"detail did not load: {page.locator('body').inner_text()} errors={errors}") from exc
                expect(page.locator(writes)).to_have_count(0)
                page.get_by_role("link", name="返回全部任务").click()
                page.locator(rows).filter(has_text=task_a.title).click()
                expect(page.get_by_role("heading", name=current_item.name)).to_be_visible(timeout=load_timeout)
                pending = page.locator('[data-filter="pending"]')
                item_rows = page.locator("#line-table tbody tr")
                expect(item_rows).to_have_count(2)
                expect(pending).to_have_text("未确认1")
                expect(page.locator(".split-3 > div").filter(has_text="待业务员确认")).to_have_text("待业务员确认1 条")
                pending.click()
                expect(item_rows).to_have_count(1)
                expect(item_rows.first).to_contain_text(current_item.name)
                expect(page.locator(writes)).to_have_count(0)
                page.get_by_role("button", name="版本与问题记录").click()
                dialog = page.get_by_role("dialog", name="版本、提交与退回问题")
                expect(dialog.get_by_text("历史合同.xlsx")).to_be_visible()
                dialog.locator(f'[data-version="{old_version.pk}"]').click()
                expect(page.get_by_role("heading", name="历史商品甲")).to_be_visible(timeout=load_timeout)
                page.reload()
                expect(page).to_have_url(re.compile(r"#/readonly/task/.*\?version=" + str(old_version.pk) + "$"))
                expect(page.get_by_role("heading", name="历史商品甲")).to_be_visible(timeout=load_timeout)
                expect(page.locator(writes)).to_have_count(0)

                page.goto(url + f"#/business/task/{task_a.pk}/{current_item.pk}")
                expect(page).to_have_url(readonly_list)
                expect(page.locator(rows)).to_have_count(2, timeout=load_timeout)
                expect(page.locator(writes)).to_have_count(0)
                page.get_by_role("button", name="退出登录").click()
                expect(page.locator("#live-login-form")).to_be_visible()
                self.assertEqual(business_writes, [])
                self.assertEqual(errors, [])

                # Start at the operator's target route before login so the positive
                # control doesn't trigger a second load while login is hydrating data.
                business = browser.new_page()
                self.assertIs(login(business, operator, "#/business/tasks")["is_readonly"], False)
                expect(business).to_have_url(url + "#/business/tasks")
                expect(business.locator(rows)).to_have_count(1, timeout=load_timeout)
                business.locator(rows).filter(has_text=task_a.title).click()
                expect(business.locator('[data-act="live-edit-code"]')).to_be_visible(timeout=load_timeout)
            finally:
                browser.close()
