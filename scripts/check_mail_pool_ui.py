"""Offline browser regression for mailbox pool statistics and list.

Run after `npm run build` in frontend. All documents, assets and APIs are
intercepted in Playwright: no server, real database, email or registration.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright

from check_admin_ui import Fixtures, ROOT

ORIGIN = "http://mail-pool.test"


class MailPoolFixtures(Fixtures):
    def __init__(self):
        super().__init__()
        self.pool_mode = "normal"
        self.source = "mailapi"
        self.pool_reads = []
        self.added = 0

    def snapshot(self, source, preview_limit=100):
        if source == "applemail":
            counts = dict(total=10, used=4, available=6, in_use=0, failed=0, disabled=0, other=0)
        elif source == "outlook":
            counts = dict(total=205, used=100, available=100, in_use=2, failed=1, disabled=2, other=0)
        elif source == "hotmail":
            counts = dict(total=0, used=0, available=0, in_use=0, failed=0, disabled=0, other=0)
        elif source == "mailapi":
            counts = dict(total=102 + self.added, used=30, available=70 + self.added, in_use=1, failed=1, disabled=0, other=0)
        else:
            counts = dict(total=307 + self.added, used=130, available=170 + self.added, in_use=3, failed=2, disabled=2, other=0)
        items = [
            dict(index=index, email=f"preview-{index}@example.invalid", mailbox="INBOX",
                 enabled=True, status="available",
                 account_type="mailapi_url" if source == "mailapi" else "microsoft_oauth", has_oauth=source != "mailapi")
            for index in range(1, min(counts["total"], preview_limit) + 1)
        ]
        if source == "applemail":
            for item in items[:counts["used"]]:
                item["status"] = "used"
        elif not source:
            for item, (status, enabled) in zip(items[1:4], (("used", False), ("failed", True), ("failed", False))):
                item.update(status=status, enabled=enabled)
        result = dict(type="applemail" if source == "applemail" else "microsoft", source=source,
                      label="Offline mailbox pool", count=counts["total"], stats=counts,
                      usage_note="AppleMail 会循环复用；已注册不是领取次数。" if source == "applemail" else "全量统计，不受前 100 条预览影响。",
                      error="", items=items, truncated=counts["total"] > preview_limit,
                      filename="offline-pool.json" if source == "applemail" else "", path="", pool_dir="mail")
        if self.pool_mode == "legacy":
            result.pop("stats")
        if self.pool_mode == "file_error":
            result.update(stats=None, error="无法读取 AppleMail 邮箱池，请检查文件。", count=0, items=[])
        return result

    def handle(self, route):
        request = route.request
        parsed = urlsplit(request.url)
        if parsed.hostname != "mail-pool.test":
            self.unknown.append("external request blocked")
            return route.abort()
        if not parsed.path.startswith("/api/"):
            static_root = (ROOT / "static").resolve()
            asset = (static_root / parsed.path.lstrip("/")).resolve()
            if not asset.is_relative_to(static_root):
                return route.abort()
            if not asset.is_file():
                asset = static_root / "index.html"
            return route.fulfill(path=str(asset))
        path = parsed.path[4:]
        query = parse_qs(parsed.query)
        method = request.method
        if path.startswith("/mail-imports"):
            self.requests.append((method, path, query))
            if path == "/mail-imports/providers":
                result = {"items": [dict(type=kind, label=kind, description="离线邮箱测试", content_placeholder="邮箱导入测试", helper_text="",
                                         supports_filename=kind == "applemail", filename_label="文件名", filename_placeholder="", preview_empty_text="当前没有邮箱")
                                      for kind in ("microsoft", "applemail")]}
            elif path == "/mail-imports/snapshot":
                source = query.get("source", [""])[0]
                self.pool_reads.append(source)
                if self.pool_mode == "failure":
                    return route.fulfill(status=503, content_type="application/json", body=json.dumps({"detail": "离线模拟统计读取失败"}))
                result = self.snapshot(source, int(query.get("preview_limit", ["100"])[0]))
            elif method == "POST" and path in {"/mail-imports", "/mail-imports/delete", "/mail-imports/batch-delete"}:
                self.writes.append((method, path, request.post_data_json))
                self.added += 1 if path == "/mail-imports" else -1
                # Mutation responses intentionally contain the full, unfiltered pool.
                result = dict(type="microsoft", summary=dict(total=1, success=1, failed=0), snapshot=self.snapshot(""), errors=[], meta={})
            else:
                self.unknown.append(method + " " + path)
                return route.abort()
            return route.fulfill(content_type="application/json", body=json.dumps(result, ensure_ascii=False))
        if path == "/config":
            if method == "PUT":
                self.writes.append((method, path, request.post_data_json))
                self.source = request.post_data_json["data"].get("mail_import_source", self.source)
            return route.fulfill(content_type="application/json", body=json.dumps(dict(mail_provider="microsoft", mail_import_source=self.source, default_executor="protocol")))
        # Reuse only unrelated dashboard fixtures, with the fake URL rewritten in memory.
        class ProxyRequest:
            url = "http://127.0.0.1" + parsed.path + ("?" + parsed.query if parsed.query else "")

            def __getattr__(self, name):
                return getattr(request, name)

        class ProxyRoute:
            request = ProxyRequest()

            def __getattr__(self, name):
                return getattr(route, name)

        return super().handle(ProxyRoute())


def main():
    output = ROOT / "dist" / "mail-pool-preview"
    output.mkdir(parents=True, exist_ok=True)
    checks = []

    def passed(text):
        checks.append(text)
        print("PASS", text, flush=True)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1440, "height": 1050}, locale="zh-CN", timezone_id="Asia/Shanghai")
        fixtures = MailPoolFixtures()
        context.route("**/*", fixtures.handle)
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.set_default_timeout(10000)

        def metric(card, title, value):
            node = card.locator(".ant-statistic").filter(has=page.get_by_text(title, exact=True))
            expect(node.locator(".ant-statistic-content")).to_have_text(str(value))

        def choose(select, text):
            select.locator('xpath=ancestor::div[contains(@class, "ant-select-selector")]').click()
            page.locator('.ant-select-dropdown:not(.ant-select-dropdown-hidden)').get_by_text(text, exact=True).click()

        def button(text):
            return page.get_by_role("button").filter(has_text=re.compile("^" + r"\s*".join(re.escape(char) for char in text) + "$"))

        page.goto(ORIGIN + "/", wait_until="networkidle")
        dashboard = page.locator(".dash-pool-card").filter(has_text="邮箱池可用")
        expect(dashboard.locator(".dash-pool-value")).to_have_text("170")
        expect(dashboard.locator(".dash-pool-suffix")).to_have_text("/ 307")
        expect(dashboard.locator(".dash-pool-meta")).to_contain_text("使用中 3 · 失败 2 · 禁用 2")
        assert ("GET", "/mail-imports/snapshot", {"type": ["microsoft"], "preview_limit": ["1"]}) in fixtures.requests
        page.screenshot(path=str(output / "dashboard-mail-pool.png"), full_page=True)
        dashboard.get_by_role("button", name="进入邮箱池").click()
        expect(page).to_have_url(ORIGIN + "/mail-pool")
        card = page.locator(".ant-card").filter(has=page.get_by_text("邮箱列表", exact=True))
        metric(card, "邮箱总数", 307)
        metric(card, "已使用", 130)
        metric(card, "剩余可用", 170)
        assert not fixtures.writes
        passed("Dashboard and mailbox list agree on pool totals and availability without writes")

        select = page.get_by_role("combobox", name="邮箱来源")
        refresh_list = card.get_by_role("button", name="刷新邮箱列表")
        choose(select, "MailAPI URL（邮箱----mailapi_url）")
        metric(card, "邮箱总数", 102)
        metric(card, "已使用", 30)
        metric(card, "剩余可用", 70)
        assert fixtures.pool_reads[-1] == "mailapi"
        passed("Changing source displays only that source's server-side full statistics")

        fixtures.pool_mode = "failure"
        refresh_list.click()
        expect(card.get_by_text("邮箱池统计暂不可用")).to_be_visible()
        metric(card, "邮箱总数", "—")
        fixtures.pool_mode = "normal"
        refresh_list.click()
        metric(card, "邮箱总数", 102)
        choose(select, "Hotmail（微软号池）")
        metric(card, "邮箱总数", 0)
        metric(card, "剩余可用", 0)
        expect(card.get_by_text("邮箱池统计暂不可用")).to_have_count(0)
        passed("Read failures are unknown, while an actual empty source shows valid zeros")

        choose(select, "AppleMail / 小苹果")
        metric(card, "已注册", 4)
        metric(card, "尚未注册", 6)
        expect(card).to_contain_text("循环复用")
        fixtures.pool_mode = "file_error"
        refresh_list.click()
        metric(card, "邮箱总数", "—")
        fixtures.pool_mode = "normal"
        refresh_list.click()
        metric(card, "邮箱总数", 10)
        passed("AppleMail has honest registered/unregistered labels and unreadable-file state")

        page.set_viewport_size({"width": 430, "height": 932})
        page.goto(ORIGIN + "/", wait_until="networkidle")
        expect(dashboard.locator(".dash-pool-value")).to_have_text("170")
        expect(dashboard.locator(".dash-pool-suffix")).to_have_text("/ 307")
        overflow = page.evaluate("({width:document.documentElement.clientWidth,scroll:document.documentElement.scrollWidth})")
        assert overflow["scroll"] <= overflow["width"] + 2, overflow
        page.screenshot(path=str(output / "dashboard-mail-pool-mobile.png"), full_page=True)
        passed("Dashboard mailbox card fits the mobile viewport")

        page.set_viewport_size({"width": 1440, "height": 1050})
        mailbox_menu = page.get_by_role("menuitem", name="邮箱池", exact=True)
        mailbox_menu.click()
        expect(page).to_have_url(ORIGIN + "/mail-pool")
        expect(mailbox_menu).to_have_class(re.compile(r"\bant-menu-item-selected\b"))
        expect(page.get_by_role("heading", name="邮箱池", exact=True)).to_be_visible()
        mailbox_list = card
        metric(mailbox_list, "邮箱总数", 307)
        expect(mailbox_list.get_by_text("preview-1@example.invalid", exact=True)).to_be_visible()
        mailbox_list.get_by_title("2", exact=True).click()
        expect(mailbox_list.get_by_text("preview-21@example.invalid", exact=True)).to_be_visible()
        list_status = mailbox_list.get_by_role("combobox", name="邮箱状态")
        choose(list_status, "可用")
        expect(mailbox_list.get_by_text("preview-1@example.invalid", exact=True)).to_be_visible()
        mailbox_search = mailbox_list.get_by_role("textbox", name="搜索邮箱地址")
        mailbox_search.fill(" PREVIEW-307@EXAMPLE.INVALID ")
        expect(mailbox_list.get_by_text("preview-307@example.invalid", exact=True)).to_be_visible()
        expect(mailbox_list.get_by_role("row")).to_have_count(2)
        assert ("GET", "/mail-imports/snapshot", {"type": ["microsoft"], "preview_limit": ["500"]}) in fixtures.requests
        passed("Sidebar mailbox list shows the full snapshot, supports paging and finds email addresses")

        choose(list_status, "失败")
        expect(mailbox_list.get_by_text("没有匹配的邮箱", exact=True)).to_be_visible()
        mailbox_search.fill(" PREVIEW-3@EXAMPLE.INVALID ")
        expect(mailbox_list.get_by_text("preview-3@example.invalid", exact=True)).to_be_visible()
        mailbox_search.fill("")
        expect(mailbox_list.get_by_role("row")).to_have_count(2)
        choose(list_status, "禁用")
        expect(mailbox_list.get_by_text("preview-4@example.invalid", exact=True)).to_be_visible()
        expect(mailbox_list.get_by_role("row")).to_have_count(2)
        choose(list_status, "已使用")
        expect(mailbox_list.get_by_text("preview-2@example.invalid", exact=True)).to_be_visible()
        expect(mailbox_list.get_by_role("row")).to_have_count(2)
        metric(mailbox_list, "邮箱总数", 307)
        passed("Microsoft status filters reset pagination, intersect address search and honor status precedence")

        fixtures.added = 200
        refresh_list.click()
        expect(mailbox_list.get_by_text("当前来源共 507 条，列表、筛选和搜索仅覆盖前 500 条。")).to_be_visible()
        fixtures.added = 0
        list_source = select
        choose(list_source, "MailAPI URL（邮箱----mailapi_url）")
        metric(mailbox_list, "邮箱总数", 102)
        expect(mailbox_list.get_by_text("全部状态", exact=True)).to_be_visible()
        expect(mailbox_list.get_by_role("cell", name="MailAPI URL", exact=True).first).to_be_visible()
        choose(list_source, "Hotmail（微软号池）")
        expect(mailbox_list.get_by_text("当前来源没有邮箱")).to_be_visible()
        fixtures.pool_mode = "failure"
        refresh_list.click()
        expect(mailbox_list.get_by_text("邮箱列表暂不可用")).to_be_visible()
        fixtures.pool_mode = "normal"
        choose(list_source, "AppleMail / 小苹果")
        expect(mailbox_list.get_by_role("columnheader", name="文件夹")).to_be_visible()
        expect(mailbox_list.get_by_role("cell", name="尚未注册", exact=True).first).to_be_visible()
        choose(list_status, "已注册")
        expect(mailbox_list.get_by_text("preview-1@example.invalid", exact=True)).to_be_visible()
        expect(mailbox_list.get_by_role("row")).to_have_count(5)
        choose(list_status, "尚未注册")
        expect(mailbox_list.get_by_text("preview-5@example.invalid", exact=True)).to_be_visible()
        expect(mailbox_list.get_by_role("row")).to_have_count(7)
        assert not fixtures.writes
        passed("Source changes reset the filter, AppleMail uses registration statuses, and writes remain absent")

        page.set_viewport_size({"width": 1440, "height": 720})
        page.get_by_role("menuitem", name=re.compile(r"全局配置$")).click()
        expect(page).to_have_url(ORIGIN + "/settings")
        page.set_viewport_size({"width": 1440, "height": 1050})
        page.get_by_role("tab").filter(has_text="邮箱").click()
        panel = page.locator(".ant-card").filter(has=page.locator(".ant-card-head-title").get_by_text("邮箱导入", exact=True))
        metric(panel, "邮箱总数", 102)
        expect(panel).to_contain_text("当前预览: 100 / 102 条")
        page.screenshot(path=str(output / "settings-mail-pool.png"), full_page=True)
        passed("Settings honors the saved source and does not infer totals from preview length")

        panel.locator("textarea").fill("new@example.invalid----https://example.invalid/mail")
        button("确认导入").click()
        metric(panel, "邮箱总数", 103)
        metric(panel, "剩余可用", 71)
        expect(panel).to_contain_text("当前预览: 100 / 103 条")
        button("删除").first.click()
        page.get_by_role("tooltip").get_by_role("button", name=re.compile("删.*除")).click()
        metric(panel, "邮箱总数", 102)
        metric(panel, "剩余可用", 70)
        passed("Import/delete refresh the selected source, ignoring full-pool mutation snapshots")

        fixtures.pool_mode = "legacy"
        button("刷新统计与预览").click()
        expect(panel.get_by_text("邮箱池统计暂不可用")).to_be_visible()
        metric(panel, "邮箱总数", "—")
        passed("An outdated backend without stats is not rendered as zero")

        assert not errors, errors
        assert not fixtures.unknown, fixtures.unknown
        passed("No browser errors, external traffic or unexpected endpoints")
        (output / "report.json").write_text(json.dumps(dict(checks=checks, browser_errors=errors,
            mock_mutations=len(fixtures.writes), snapshot_requests=len(fixtures.pool_reads)), ensure_ascii=False, indent=2), encoding="utf-8")
        browser.close()
    print(f"{len(checks)} browser checks passed (offline fixtures only)", flush=True)


if __name__ == "__main__":
    main()
