"""Exercise the daily alert and its in-place Discord update."""

import json
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime
from types import SimpleNamespace

import pytest

from hvcwatch import config, db
from hvcwatch.email_monitor import process_email_message
from hvcwatch.research import SKILL_AGENT, SKILL_PERMISSIONS, work_once

SERVER = "https://opencode.example.org"
API = f"{SERVER}/api/session"
FIRST = "https://discord.com/api/webhooks/101/first"
SECOND = "https://discord.com/api/webhooks/102/second"
DAY = "2026-12-18"
AFTER_CLOSE = int(datetime.fromisoformat(f"{DAY}T20:15:00-05:00").timestamp())
ALERT_TIME = datetime.fromisoformat(f"{DAY}T15:00:00-05:00")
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
        date=ALERT_TIME,
    )


@pytest.mark.parametrize(
    ("mode", "invalid"),
    [
        ("legacy", None),
        ("legacy", "volume"),
        ("alert", None),
        ("alert", "symbol"),
        ("alert", "future_evidence"),
        ("alert", "empty"),
    ],
)
def test_daily_context_edits_original_messages(daily_alert, http_mock, mode, invalid):
    """Save one result for both messages and resume an edit without resubmitting."""
    report = REPORT
    if invalid == "symbol":
        report = REPORT | {"symbol": "GRMN"}
    if invalid == "volume":
        report = REPORT | {
            "volume_context": REPORT["volume_context"] | {"volume": 10**309}
        }
    if mode == "alert":
        available = ALERT_TIME.isoformat()
        if invalid == "future_evidence":
            available = f"{DAY}T15:01:00-05:00"
        catalyst = REPORT["catalysts_ranked"][0] | {
            "evidence": [{"source": "Nasdaq, Dec 11", "available_at": available}]
        }
        report = {
            "symbol": report["symbol"],
            "session": DAY,
            "catalysts_ranked": [] if invalid == "empty" else [catalyst],
        }
    model = {"id": "gpt-6.2-sol", "providerID": "openai", "variant": "medium"}
    http_mock.post(
        API,
        json={
            "data": {
                "id": "ses_daily",
                "agent": SKILL_AGENT,
                "model": model,
                "permissions": SKILL_PERMISSIONS,
            }
        },
    )
    http_mock.post(API + "/ses_daily/prompt", json={"data": {}})
    http_mock.get(
        API + "/ses_daily/message",
        json={
            "data": [
                {"type": "idle", "outcome": "succeeded"},
                {
                    "type": "assistant",
                    "agent": SKILL_AGENT,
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
    process_email_message(daily_alert)
    if mode == "legacy":
        with closing(db._get_connection()) as conn, conn:
            conn.execute("ALTER TABLE daily_context_jobs DROP COLUMN alert_at")
            conn.execute("UPDATE daily_context_jobs SET due=?", (AFTER_CLOSE,))
    due = AFTER_CLOSE if mode == "legacy" else int(ALERT_TIME.timestamp())
    work_once(due - 1)
    assert [call.request.url for call in http_mock.calls] == [
        FIRST + "?wait=true",
        SECOND + "?wait=true&thread_id=501",
    ]
    # Even if processing is delayed, the prompt must retain the email's cutoff.
    start = due + 60 if invalid == "future_evidence" else due
    for now in range(start, start + 181, 30):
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
    assert json.loads(requests[2].body)["agent"] == SKILL_AGENT
    assert json.loads(requests[2].body)["permissions"] == SKILL_PERMISSIONS
    prompt = json.loads(requests[3].body)
    if mode == "legacy":
        assert prompt["skills"] == [{"id": "volume-catalyst-attribution"}]
    else:
        assert ALERT_TIME.isoformat() in prompt["text"]
        assert not prompt.get("skills")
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
    if invalid == "empty":
        assert description == "No supported catalyst found yet"
    elif invalid:
        assert "Research unavailable" in description
        assert "Nasdaq" not in description
    else:
        assert "+2.08%" not in description
        assert description == "1. **95%** · Nasdaq-100 addition"


def test_daily_context_does_not_prompt_an_unrestricted_session(daily_alert, http_mock):
    """Reject a server that ignores the requested restriction."""
    model = {"id": "gpt-6.2-sol", "providerID": "openai", "variant": "medium"}
    http_mock.post(
        API,
        json={"data": {"id": "ses_daily", "agent": SKILL_AGENT, "model": model}},
    )

    process_email_message(daily_alert)
    work_once(AFTER_CLOSE)

    assert [call.request.url for call in http_mock.calls] == [
        FIRST + "?wait=true",
        SECOND + "?wait=true&thread_id=501",
        API,
    ]


def test_disabling_daily_context_pauses_unstarted_jobs(
    daily_alert, http_mock, monkeypatch
):
    """A legacy research channel must not cause a paused daily job to start."""
    process_email_message(daily_alert)
    with closing(db._get_connection()) as conn, conn:
        conn.execute("UPDATE daily_context_jobs SET session_id='ses_saved'")
    settings = replace(
        config.get_settings(),
        daily_hvc_context=False,
        research_webhook_url="https://discord.com/api/webhooks/103/research",
    )
    assert settings.research_enabled
    monkeypatch.setattr(config, "get_settings", lambda: settings)

    work_once(AFTER_CLOSE)

    assert len(http_mock.calls) == 2


def test_daily_jobs_are_invisible_to_a_legacy_worker(daily_alert, monkeypatch):
    """A rollback must leave the legacy queue eligible without picking up daily edits."""
    settings = replace(
        config.get_settings(),
        research_webhook_url="https://discord.com/api/webhooks/103/research",
    )
    monkeypatch.setattr(config, "get_settings", lambda: settings)
    process_email_message(daily_alert)
    db.record_alert("SPY", "weekly", date.fromisoformat(DAY))

    with closing(db._get_connection()) as conn:
        eligible = conn.execute(
            "SELECT ticker, timeframe FROM research_jobs WHERE due <= ? ORDER BY due",
            (AFTER_CLOSE,),
        ).fetchall()

    assert eligible == [("SPY", "weekly")]
