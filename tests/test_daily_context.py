"""Exercise the daily alert and its in-place Discord update."""

import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from hvcwatch.email_monitor import process_email_message
from hvcwatch.research import work_once

SERVER = "https://opencode.example.org"
API = f"{SERVER}/api/session"
FIRST = "https://discord.com/api/webhooks/101/first"
SECOND = "https://discord.com/api/webhooks/102/second"
DAY = "2026-12-18"
AFTER_CLOSE = int(datetime.fromisoformat(f"{DAY}T20:15:00-05:00").timestamp())
REPORT = {
    "symbol": "GM",
    "session": DAY,
    "volume_context": {
        "close": 85.1,
        "prior_close": 83.37,
        "daily_change_pct": 2.08,
        "open": 83.11,
        "day_high": 86.37,
        "day_low": 82.06,
        "volume": 75831201,
        "prior_20_session_avg_volume": 6683758.55,
        "relative_volume": 11.3456,
        "hvc_qualified": True,
        "note": "Alpaca SIP vendor-day bars.",
    },
    "catalysts_ranked": [
        {
            "rank": 1,
            "catalyst": "Nasdaq-100 addition",
            "confidence_pct": 95,
            "detail": "Heavy trading at the close.",
            "evidence": ["Nasdaq, Dec 11"],
        }
    ],
    "follow_through_after_volume_day": {"note": "None."},
}


@pytest.fixture
def daily_alert(override_settings, http_mock, monkeypatch):
    """Configure two real webhook-shaped URLs and one daily alert."""
    override_settings(
        daily_hvc_context=True,
        opencode_url=SERVER,
        opencode_password="test",
        discord_webhook_url=FIRST,
        discord_webhook_urls=SECOND + "?thread_id=501&wait=false",
    )
    monkeypatch.setattr(
        "hvcwatch.notification.get_company_name", lambda _: "General Motors"
    )
    http_mock.post(FIRST + "?wait=true", json={"id": "301"})
    http_mock.post(SECOND + "?wait=true&thread_id=501", json={"id": "302"})
    return SimpleNamespace(
        subject="Symbol: GM was added to HVC",
        date=datetime.fromisoformat(f"{DAY}T15:00:00-05:00"),
    )


@pytest.mark.parametrize("wrong_symbol", [False, True])
def test_daily_context_edits_original_messages(daily_alert, http_mock, wrong_symbol):
    """Save one result for both messages and resume an edit without resubmitting."""
    report = REPORT | {"symbol": "GRMN"} if wrong_symbol else REPORT
    model = {"id": "gpt-6.2-sol", "providerID": "openai", "variant": "medium"}
    http_mock.post(
        API, json={"data": {"id": "ses_daily", "agent": "build", "model": model}}
    )
    http_mock.post(API + "/ses_daily/prompt", json={"data": {}})
    http_mock.get(
        API + "/ses_daily/message",
        json={
            "data": [
                {"type": "idle", "outcome": "succeeded"},
                {
                    "type": "assistant",
                    "agent": "build",
                    "finish": "stop",
                    "content": [{"type": "text", "text": json.dumps(report)}],
                },
            ]
        },
    )
    http_mock.patch(FIRST + "/messages/301", status=200)
    http_mock.patch(SECOND + "/messages/302?thread_id=501", status=503)
    http_mock.patch(SECOND + "/messages/302?thread_id=501", status=200)

    process_email_message(daily_alert)
    work_once(AFTER_CLOSE - 1)
    assert [call.request.url for call in http_mock.calls] == [
        FIRST + "?wait=true",
        SECOND + "?wait=true&thread_id=501",
    ]
    for now in range(AFTER_CLOSE, AFTER_CLOSE + 181, 30):
        work_once(now)

    requests = [call.request for call in http_mock.calls]
    assert [request.method for request in requests] == [
        "POST",
        "POST",
        "POST",
        "POST",
        "GET",
        "PATCH",
        "PATCH",
        "PATCH",
    ]
    assert json.loads(requests[2].body)["model"] == model
    assert json.loads(requests[3].body)["skills"] == [
        {"id": "volume-catalyst-attribution"}
    ]
    assert [request.url for request in requests[-3:]] == [
        FIRST + "/messages/301",
        SECOND + "/messages/302?thread_id=501",
        SECOND + "/messages/302?thread_id=501",
    ]
    pending = json.loads(requests[0].body)["embeds"][0]
    assert pending["title"] == "GM: General Motors"
    assert pending["description"] == "Research pending"
    assert not pending.get("fields")
    final = json.loads(requests[-1].body)["embeds"][0]
    assert pending["title"] == final["title"]
    assert pending["thumbnail"] == final["thumbnail"]
    assert requests[-2].body == requests[-1].body
    description = final["description"]
    assert not final.get("fields")
    assert "HVC context" not in description and "RVOL" not in description
    if wrong_symbol:
        assert "Research unavailable" in description
        assert "Nasdaq" not in description
    else:
        assert "+2.08%" not in description
        assert description == "1. **95%** · Nasdaq-100 addition"
