"""Guardian Open Platform API support. Response shape follows the documented /search format."""
import pytest

import ingest

SRC = {"name": "The Guardian", "type": "guardian_api", "api_tag": "football/manchester-united",
       "url": "https://www.theguardian.com/football/manchester-united/rss", "filter": "tags"}


def result(title, tags, trail="", date="2026-12-05T21:30:12Z", url=None):
    return {"id": "football/x", "type": "article", "webTitle": title,
            "webUrl": url or f"https://www.theguardian.com/football/2026/dec/05/{abs(hash(title))}",
            "webPublicationDate": date,
            "fields": {"trailText": trail, "thumbnail": "https://media.guim.co.uk/x/500.jpg"},
            "tags": [{"id": f"football/{t.lower().replace(' ', '-')}", "type": "keyword", "webTitle": t} for t in tags]}


def api(*results):
    return {"response": {"status": "ok", "userTier": "developer", "total": len(results), "results": list(results)}}


def test_parses_articles_into_app_format():
    out = ingest.parse_guardian(api(result("Midfield rebuild talk", ["Manchester United", "Football"],
                                           trail="<strong>Analysis</strong> of the plan")), SRC)
    assert len(out) == 1
    a = out[0]
    assert a["source"] == "The Guardian" and a["title"] == "Midfield rebuild talk"
    assert a["published"] == "2026-12-05T21:30:12+00:00"
    assert a["summary"] == "Analysis of the plan" and a["image"].startswith("https://")


def test_same_relevance_rule_as_rss():
    data = api(result("10 talking points from the weekend", ["Premier League", "Manchester United", "Arsenal"]),
               result("Why Pochettino changed the shape", ["Premier League", "Manchester United"]))
    titles = [a["title"] for a in ingest.parse_guardian(data, SRC)]
    assert titles == ["Why Pochettino changed the shape"]  # roundup dropped, keyword rescues the other


def test_skips_incomplete_and_handles_empty_response():
    bad = result("No date", ["Manchester United"])
    bad["webPublicationDate"] = ""
    assert ingest.parse_guardian(api(bad), SRC) == []
    assert ingest.parse_guardian({}, SRC) == []
    assert ingest.parse_guardian({"message": "Unauthorized"}, SRC) == []


def test_without_key_falls_back_to_rss(monkeypatch):
    monkeypatch.delenv("GUARDIAN_API_KEY", raising=False)
    monkeypatch.setattr(ingest, "fetch_guardian", lambda *a: pytest.fail("API must not be called without a key"))
    monkeypatch.setattr(ingest, "fetch", lambda url: b"<rss version='2.0'><channel></channel></rss>")
    assert ingest.fetch_source(SRC) == []


def test_errors_never_contain_the_key(monkeypatch, caplog):
    class Resp:
        status_code, ok = 403, False
    monkeypatch.setattr(ingest.requests, "get", lambda *a, **k: Resp())
    monkeypatch.setattr(ingest.time, "sleep", lambda s: None)
    secret = "abc123-very-secret"
    with pytest.raises(RuntimeError) as err:
        ingest.fetch_guardian(SRC, secret)
    assert secret not in str(err.value) and secret not in caplog.text
    assert "403" in str(err.value)
