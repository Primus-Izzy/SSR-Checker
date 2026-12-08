import json

import pytest

from ssr_checker.config import ConfigError, load_settings
from ssr_checker.inputs import InputError, parse_text, read_urls
from ssr_checker.targets import TargetNotAllowed, TargetPolicy, clean_url_list, validate_target_url


def test_clean_url_list_normalises_dedupes_and_reports():
    urls, rejected = clean_url_list([
        " example.com ", "https://example.com", "example.com", "# a comment", "", "ftp://example.com/x",
        "http://exa mple.com", "javascript:alert(1)",
    ])
    assert urls == ["https://example.com"]
    assert [r[0] for r in rejected] == ["ftp://example.com/x", "http://exa mple.com", "javascript:alert(1)"]


def test_validate_target_url_checks_scheme_and_host():
    public = TargetPolicy(resolver=lambda host, port: ["93.184.215.14"])  # resolver seam: no network needed
    assert validate_target_url("https://example.com/a?b=1", public) == "https://example.com/a?b=1"
    for bad in ("", "file:///etc/passwd", "http://", "http://host:99999", "x" * 3000):
        with pytest.raises(TargetNotAllowed):
            validate_target_url(bad, public)


def test_read_txt_csv_json(tmp_path):
    assert read_urls("a.txt", b"# header\nhttps://a.test\n\nb.test\n") == ["https://a.test", "b.test"]
    csv_data = b"name,Website\nA,https://a.test\nB,https://b.test\n"
    assert read_urls("a.csv", csv_data) == ["https://a.test", "https://b.test"]
    assert read_urls("a.csv", b"name,link\nA,https://a.test\n", url_column="link") == ["https://a.test"]
    assert read_urls("a.csv", b"https://a.test\nhttps://b.test\n") == ["https://a.test", "https://b.test"]
    assert read_urls("a.json", json.dumps(["a.test", {"url": "b.test"}]).encode()) == ["a.test", "b.test"]
    assert read_urls("a.json", json.dumps({"urls": ["a.test"]}).encode()) == ["a.test"]


def test_read_xlsx(tmp_path):
    from openpyxl import Workbook
    import io

    wb = Workbook()
    ws = wb.active
    ws.append(["Company", "URL"])
    ws.append(["A", "https://a.test"])
    ws.append(["B", None])
    ws.append(["C", "c.test"])
    buffer = io.BytesIO()
    wb.save(buffer)
    assert read_urls("list.xlsx", buffer.getvalue()) == ["https://a.test", "c.test"]


def test_read_errors():
    with pytest.raises(InputError, match="Unsupported"):
        read_urls("a.exe", b"")
    with pytest.raises(InputError, match="Column 'nope' not found"):
        read_urls("a.csv", b"url\nx\n", url_column="nope")
    with pytest.raises(InputError):
        read_urls("a.json", b"{not json")
    assert parse_text("a\n#b\n\n c ") == ["a", "c"]


def test_production_refuses_placeholder_secret(monkeypatch):
    monkeypatch.setenv("SSR_ENV", "production")
    for value in ("", "change-me-in-production", "short"):
        monkeypatch.setenv("SECRET_KEY", value)
        with pytest.raises(ConfigError, match="SECRET_KEY"):
            load_settings()
    monkeypatch.setenv("SECRET_KEY", "x" * 40)
    assert load_settings().is_production


def test_development_generates_temporary_secret(monkeypatch):
    monkeypatch.setenv("SSR_ENV", "development")
    monkeypatch.delenv("SECRET_KEY", raising=False)
    first, second = load_settings().secret_key, load_settings().secret_key
    assert len(first) >= 32 and first != second
