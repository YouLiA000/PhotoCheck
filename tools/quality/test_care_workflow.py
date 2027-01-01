"""Optional development checks. Use a separate test environment with Chromium."""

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
            page.locator("#batchList button").nth(i).click()
        expect(page.locator("#btnProcess")).to_be_enabled(timeout=90000)
        repeat = page.get_by_role("checkbox", name=re.compile("与同页编号相同"))
        expect(repeat).not_to_be_checked()
        expect(page.locator("#reviewNote")).to_contain_text("重复信息")
        if i:
            repeat.check()
            page.locator("#method").select_option("mosaic")
            expect(page.locator("#hintLine")).to_contain_text("保单号")
            expect(page.locator("#reviewNote")).not_to_contain_text("重复信息")
        page.locator("#btnProcess").click()
        expect(page.locator("#approve")).to_be_visible(timeout=90000)
        if not i:
            expect(page.locator("#delivery")).to_contain_text("确认")
            page.once("dialog", lambda dialog: dialog.accept())
        page.locator("#approve").click()
        expect(page.locator("#batchCount")).to_have_text(f"{i + 1} / 2")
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
    page.locator('[data-view="detect"]').click()
    expect(page.locator('#overlay rect[stroke="#7e22ce"]')).to_have_count(1)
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
