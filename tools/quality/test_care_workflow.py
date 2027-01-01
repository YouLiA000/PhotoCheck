"""Optional development checks. Use a separate test environment with Chromium."""

from dataclasses import replace
from io import BytesIO
import re
import threading
from zipfile import ZipFile

import pytest
from PIL import Image

pytest.importorskip("hypothesis")
pytest.importorskip("pytest_playwright")
from hypothesis import given, settings, strategies as st  # noqa: E402
from playwright.sync_api import expect  # noqa: E402

from app import server, service  # noqa: E402
from app.tests.test_care_export import care_page  # noqa: E402
from app.tests.test_delivery import evict_cleanup_receipt  # noqa: E402
from photocheck.detectors.a_engine.core.detect.fields import detect_fields  # noqa: E402
from photocheck.detectors.a_engine.core.detect.ocr import TextBlock  # noqa: E402
from photocheck.network_guard import OfflineGuard  # noqa: E402


@settings(max_examples=300, database=None, derandomize=True, deadline=None)
@given(st.sampled_from(["病历号", "就诊号", "社保卡号", "医保号", "保单号"]),
       st.sampled_from(["：", ":", "=", " ", ""]), st.text("0123456789", min_size=7, max_size=15),
       st.sampled_from(["年龄:23", "科室：内科", "费用:9200元", "药品规格:125mg", "检验项目:血糖"]),
       st.booleans())
def test_id_boundary(label, separator, digits, suffix, wide):
    token = "XT8" + digits  # Avoid the independent phone and national ID formats.
    printed = "".join(chr(ord(c) + 0xFEE0) for c in token) if wide else token
    prefix = label + separator
    lines = [TextBlock(prefix + printed + suffix, (25, 20, 720, 30), 0.96),
             TextBlock(token, (25, 90, 320, 30), 0.96)]
    found, spans = detect_fields(lines, "demo", [])
    assert spans == {0: [(len(prefix), len(prefix + printed))], 1: [(0, len(token))]}
    assert [item.details["needs_review"] for item in found] == [False, True]
    assert found[0].subtype == found[1].subtype


@pytest.fixture
def local_app(page, tmp_path, monkeypatch):
    monkeypatch.setattr(service, "SESSION", service.Session())
    for name in ("UPLOADS", "OUTPUTS"):
        folder = tmp_path / name
        folder.mkdir()
        monkeypatch.setattr(service, name, folder)
    page.set_default_timeout(90000)
    with server.serve(port=0) as srv, OfflineGuard():
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{srv.server_port}/"
            page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(url) else r.abort())
            assert page.goto(url).ok
            yield page
        finally:
            srv.shutdown()
            thread.join(3)
            service.SESSION.clear()


def test_two_forms_to_zip(local_app, tmp_path):
    """Select two files at once, approve separately and verify real ZIP pixels."""
    page = local_app
    paths = [tmp_path / "first.png", tmp_path / "second.png"]
    for path, policy in zip(paths, ("BX71289346", "BX71289348")):
        care_page(policy)[0].save(path)
    page.locator("#file").set_input_files(paths)
    for i in range(2):
        if i:
            page.locator("#nextReview").click()
            expect(page.locator("#stageTitle")).to_have_text(paths[i].name)
        expect(page.locator("#btnProcess")).to_be_enabled(timeout=90000)
        repeat = page.get_by_role("checkbox", name=re.compile("与同页编号相同"))
        expect(repeat).not_to_be_checked()
        expect(page.locator("#reviewNote")).to_contain_text("重复信息")
        if not i:
            page.locator("#reviewScope").select_option("pending")
            expect(page.locator("#list .item:visible")).to_have_count(1)
            expect(page.locator("#reviewCurrent")).to_contain_text("保留")
        else:
            expect(page.locator("#reviewScope")).to_have_value("all")
            expect(page.locator("#zoomReset")).to_have_text("100%")
            repeat.check()
            page.locator("#method").select_option("mosaic")
            expect(page.locator("#hintLine")).to_contain_text("保单号")
            expect(page.locator("#reviewNote")).not_to_contain_text("重复信息")
        page.locator("#btnProcess").click()
        expect(page.locator("#approve")).to_be_visible(timeout=90000)
        if not i:
            expect(page.locator("#delivery")).to_contain_text("确认")
            page.locator('[data-view="compare"]').click()
            page.locator("#cmpRange").press("ArrowRight")
            expect(page.locator("#cmpRange")).to_have_value("51")
            expect(page.locator("#zoomReset")).to_have_text("400%")
            page.once("dialog", lambda dialog: dialog.accept())
        page.locator("#approve").click()
        expect(page.locator("#batchCount")).to_have_text(f"{i + 1} / 2")
    expect(page.locator("#nextReview")).to_be_hidden()
    page.locator("#batchList button").first.click()
    expect(page.locator("#reviewScope")).to_have_value("pending")
    expect(page.locator("#cmpRange")).to_be_visible()
    expect(page.locator("#cmpRange")).to_have_value("51")
    expect(page.locator("#zoomReset")).to_have_text("400%")
    expect(page.locator("#batchCount")).to_have_text("2 / 2")
    with page.expect_download() as event:
        page.locator("#saveBatch").click()
    with ZipFile(event.value.path()) as archive:
        assert archive.namelist() == ["photo-01.png", "photo-02.png"]
        for i, member in enumerate(archive.namelist()):
            with Image.open(paths[i]) as source, Image.open(BytesIO(archive.read(member))) as output:
                area = (745, 570, 1250, 650)
                before = source.crop(area).convert("L")
                after = output.crop(area).convert("L")
                assert before.getextrema() == (0, 255)
                if i:
                    assert not any(a < 128 and b != 0 for a, b in zip(before.getdata(), after.getdata()))
                else:
                    assert before.tobytes() == after.tobytes()
    page.once("dialog", lambda dialog: dialog.accept())
    page.locator("#endBatch").click()
    expect(page.locator("#batch")).to_be_hidden()
    assert not list(service.UPLOADS.iterdir()) and not list(service.OUTPUTS.iterdir())


def test_keep_right_column(local_app, tmp_path):
    """Run the dense-text false positive through real OCR, export and confirmation."""
    page = local_app
    source, boxes, _ = care_page()
    path = tmp_path / "columns.png"
    source.save(path)
    page.locator("#file").set_input_files(path)
    expect(page.locator("#btnProcess")).to_be_enabled(timeout=90000)
    rectangles = page.locator("#overlay rect")
    expect(rectangles).to_have_count(11)
    for index, rect in enumerate(rectangles.all()):
        page.locator(f"#choice-{index}").set_checked(int(rect.get_attribute("x")) < 700)
    expect(page.locator("#list input:checked")).to_have_count(8)
    page.locator("#btnProcess").click()
    expect(page.locator("#delivery.confirm")).to_contain_text("多行文字", timeout=90000)
    expect(page.locator("#reviewNote")).to_contain_text("紫色")
    page.locator("#locateIssues").click()
    expect(page.locator("#reviewScope")).to_have_value("issues")
    expect(page.locator("#nextFinding")).to_be_focused()
    expect(page.locator('#overlay rect.located[stroke="#7e22ce"]')).to_have_count(1)
    expect(page.locator("#coverQr")).to_be_hidden()
    requests = []
    page.on("request", lambda r: requests.append(r) if r.url.endswith("/api/download") else None)
    page.once("dialog", lambda dialog: dialog.dismiss())
    page.locator("#dlImage").click()
    page.once("dialog", lambda dialog: dialog.accept())
    with page.expect_download() as saved:
        page.locator("#dlImage").click()
    assert len(requests) == 1
    with Image.open(saved.value.path()) as output:
        right = (720, 0, *source.size)
        assert output.convert("RGB").crop(right).tobytes() == source.crop(right).tobytes()
        for box in boxes:
            before = source.crop(box).convert("L")
            after = output.crop(box).convert("L")
            assert before.getextrema() == (0, 255)
            assert not any(a < 128 and b != 0 for a, b in zip(before.getdata(), after.getdata()))
    page.locator("#reviewAction").press("Enter")
    expect(page.locator("#report")).to_be_hidden()
    expect(page.locator("#viewport")).to_be_focused()
    expect(page.locator('#overlay rect[data-box="0"]')).to_have_count(1)
    page.locator("#viewport").press("Control+z")
    expect(page.locator("#overlay [data-box]")).to_have_count(0)
    expect(page.locator("#dlImage")).to_be_hidden()


def test_narrow_keyboard_review_and_recovery(local_app, tmp_path):
    page = local_app
    page.set_viewport_size({"width": 390, "height": 844})
    path = tmp_path / "narrow.png"
    care_page()[0].save(path)
    page.locator("#file").set_input_files(path)
    expect(page.locator("#btnProcess")).to_be_enabled(timeout=90000)
    expect(page.locator("#list input:checked")).to_have_count(10)
    page.locator("#reviewScope").select_option("keep")
    expect(page.locator("#list .item:visible")).to_have_count(1)
    expect(page.locator("#reviewAction")).to_have_text("改为遮盖")
    page.locator("#reviewAction").press("Enter")
    expect(page.locator("#reviewScope")).to_have_value("all")
    expect(page.locator("#nextFinding")).to_be_focused()
    expect(page.locator("#list input:checked")).to_have_count(11)
    page.locator("#prevFinding").press("Enter")
    expect(page.locator("#reviewIndex")).to_have_text("11 / 11")
    page.locator("#nextFinding").press("Space")
    expect(page.locator("#reviewIndex")).to_have_text("1 / 11")
    page.locator("#choice-0").uncheck()
    page.locator("#reviewScope").select_option("pending")
    expect(page.locator("#reviewCurrent")).to_contain_text("遮盖")
    page.locator("#jumpPanel").press("Enter")
    expect(page.locator("#btnProcess")).to_be_focused()
    page.locator("#btnProcess").press("Enter")
    expect(page.locator("#delivery.confirm")).to_be_visible(timeout=90000)
    page.locator('[data-view="compare"]').click()
    view = page.locator("#viewport")
    expect(page.locator("#cmpRange")).to_have_value("50")
    assert page.locator("body").evaluate("e => e.scrollWidth <= e.clientWidth")
    viewport = view.bounding_box()
    divider = page.locator("#cmpHandle").bounding_box()
    assert abs(divider["x"] - viewport["x"] - viewport["width"] / 2) <= 2
    page.locator("#cmpRange").press("End")
    expect(page.locator("#cmpRange")).to_have_value("100")
    page.locator('[data-view="detect"]').click()
    mark = page.locator("#overlay rect.located").bounding_box()
    assert abs(mark["x"] + mark["width"] / 2 - viewport["x"] - viewport["width"] / 2) <= 2

    key, export = next(iter(service.SESSION.published.items()))
    export.txt_path.write_bytes(b"changed synthetic report")
    page.once("dialog", lambda dialog: dialog.accept())
    page.locator("#dlImage").click()
    expect(page.locator("#report")).to_be_hidden()
    expect(page.locator("#reviewNote")).to_contain_text("旧副本已失效")
    expect(page.locator("#choice-0")).not_to_be_checked()
    expect(page.locator("#btnProcess")).to_be_focused()

    service.SESSION.analyses[key] = replace(service.SESSION.analyses[key], created_at=0)
    page.locator("#btnProcess").click()
    expect(page.locator("#retryAnalysis")).to_be_visible()
    page.once("dialog", lambda dialog: dialog.dismiss())
    page.locator("#retryAnalysis").click()
    assert key in service.SESSION.analyses
    page.once("dialog", lambda dialog: dialog.accept())
    page.locator("#retryAnalysis").click()
    expect(page.locator("#btnProcess")).to_be_enabled(timeout=90000)
    assert key not in service.SESSION.analyses
    expect(page.locator("#choice-0")).to_be_checked()
    expect(page.locator("#reviewScope")).to_have_value("all")
    expect(page.locator("#zoomReset")).to_have_text("100%")
    expect(page.locator("#batch")).to_be_hidden()


def test_single_redetect_after_cleanup_receipt_eviction(local_app, tmp_path):
    page = local_app
    path = tmp_path / "expired.png"
    care_page()[0].save(path)
    page.locator("#file").set_input_files(path)
    expect(page.locator("#btnProcess")).to_be_enabled(timeout=90000)
    page.locator("#choice-0").uncheck()
    key = service.SESSION.last_analysis_id
    evict_cleanup_receipt(key)
    page.locator("#btnProcess").click()
    retry = page.locator("#retryAnalysis")
    expect(retry).to_be_visible()
    prompts = []

    def answer(dialog):
        prompts.append(dialog.message)
        if len(prompts) == 2:
            dialog.dismiss()
        else:
            dialog.accept()

    page.on("dialog", answer)
    before = service.SESSION.last_analysis_id
    with page.expect_response("**/api/cleanup") as response:
        retry.click()
    assert response.value.json() == {"cleared": False, "already_cleared": False, "unknown": True}
    expect(page.locator("main[inert]")).to_have_count(0)
    expect(retry).to_be_focused()
    assert len(prompts) == 2 and "无法确认" in prompts[1]
    assert service.SESSION.last_analysis_id == before
    retry.click()
    expect(page.locator("#btnProcess")).to_be_enabled(timeout=90000)
    assert len(prompts) == 4 and prompts[3] == prompts[1]
    assert service.SESSION.last_analysis_id not in (key, before)
    expect(retry).to_be_hidden()
    expect(page.locator("#choice-0")).to_be_checked()
    expect(page.locator("#batch")).to_be_hidden()


def test_blocked_copy_requires_repair(local_app, tmp_path, monkeypatch):
    """Inject a failed region outside the plan. Use real editing and recheck the next export."""
    page = local_app
    path = tmp_path / "recheck.png"
    care_page()[0].save(path)
    page.locator("#file").set_input_files(path)
    expect(page.locator("#btnProcess")).to_be_enabled(timeout=90000)
    page.locator("#overlay rect").first.click()
    expect(page.locator("#reviewCurrent")).to_contain_text("第 1 项")
    page.locator("#zoomReset").click()
    page.locator("#btnManual").click()
    canvas = page.locator("#wrap")
    canvas.scroll_into_view_if_needed()
    rect = canvas.bounding_box()
    viewport = page.locator("#viewport").bounding_box()
    assert rect["y"] >= viewport["y"] - 1
    assert rect["y"] + rect["height"] <= viewport["y"] + viewport["height"] + 1
    page.mouse.move(rect["x"] + 10, rect["y"] + 20)
    page.mouse.down()
    page.mouse.move(rect["x"] + 70, rect["y"] + 60, steps=4)
    page.mouse.up()
    expect(page.locator("#overlay [data-box]").first).to_be_visible()
    page.locator("#btnUndo").click()
    page.locator("#btnManual").click()
    with monkeypatch.context() as patch:
        patch.setattr(service, "_find_uncovered_qr_like", lambda *a, **kw: ("completed", [[985, 24, 118, 89]]))
        page.locator("#btnProcess").click()
        expect(page.locator("#delivery.blocked")).to_be_visible(timeout=90000)
    for selector in ("#dlImage", "#btnReveal", "#tabs", "#afterWrap", "#cmpStage"):
        expect(page.locator(selector)).to_be_hidden()
    expect(page.locator("#dlJson")).to_be_visible()
    page.locator("#locateIssues").click()
    expect(page.locator("#reviewCurrent")).to_contain_text("疑似二维码")
    page.locator("#reviewAction").click()
    expect(page.locator("#reviewScope")).to_have_value("all")
    expect(page.locator("#overlay [data-box]").first).to_have_attribute("x", "985")
    expect(page.locator("#report")).to_be_hidden()
    page.locator("#btnProcess").click()
    expect(page.locator("#delivery.confirm")).to_be_visible(timeout=90000)
    expect(page.locator("#locateIssues")).to_be_hidden()
    page.once("dialog", lambda dialog: dialog.accept())
    with page.expect_download() as saved:
        page.locator("#dlImage").click()
    with Image.open(saved.value.path()) as output:
        assert output.crop((985, 24, 1103, 113)).convert("L").getextrema() == (0, 0)
