"""Exercise the durable research queue without contacting either service."""

import json
from dataclasses import replace
from datetime import date

import pytest
import requests

from hvcwatch import db
from hvcwatch.config import Settings
from hvcwatch.report import Report, research_embed, validate_report
from hvcwatch.research import work_once
from tests.helpers import WEBHOOK_URL

HOOK = "https://discord.com/api/webhooks/222/context"
SERVER = "https://opencode.example.org"
API = SERVER + "/api/session"
DAY = date(2026, 12, 11)
MODEL = {"id": "deepseek-v4.1-flash", "providerID": "opencode-go"}
REPORT = {
    "symbol": "PGY",
    "session": "2026-12-11",
    "volume_context": {
        "close": 12.34,
        "prior_close": 13.0,
        "daily_change_pct": -5.08,
        "open": 12.7,
        "day_low": 12.2,
        "volume": 6230000,
        "prior_20_session_avg_volume": 1450000,
        "relative_volume": 4.3,
        "hvc_qualified": False,
        "note": "Below the 3x threshold; vendor volume note.",
    },
    "catalysts_ranked": [
        {
            "rank": 1,
            "catalyst": "Russell inclusion",
            "confidence_pct": 95,
            "detail": "Index rebalance.",
            "evidence": ["Index notice, 2026-12-11"],
        },
        {
            "rank": 2,
            "catalyst": "Passive rebalancing",
            "confidence_pct": 30,
            "detail": "Fund flows.",
            "evidence": [],
        },
        {
            "rank": 3,
            "catalyst": "Quarter-end flows",
            "confidence_pct": 20,
            "detail": "Flow backdrop.",
            "evidence": [],
        },
    ],
    "follow_through_after_volume_day": {"note": "RBC raised its target to $57."},
}


def test_research_destination_is_separate():
    """Opting in must not add the research channel to immediate alerts."""
    settings = Settings.from_env({
        "FASTMAIL_USER": "u",
        "FASTMAIL_PASS": "p",
        "DISCORD_WEBHOOK_URL": WEBHOOK_URL,
        "RESEARCH_WEBHOOK_URL": HOOK,
        "OPENCODE_URL": SERVER,
        "OPENCODE_PASSWORD": "test",
    })
    assert settings.get_discord_webhook_urls() == [WEBHOOK_URL]
    assert settings.research_enabled
    assert not replace(settings, discord_webhook_url=HOOK).research_enabled
    alias = HOOK.replace("/api/", "/api/v10/") + "?wait=true"
    assert not replace(settings, discord_webhook_urls=alias).research_enabled
    assert not replace(
        settings, opencode_url="http://insecure.example.org"
    ).research_enabled


@pytest.mark.parametrize("creation_failures", [0, 3])
def test_lost_prompt_response_resumes_session(
    override_settings, http_mock, creation_failures
):
    """A timeout after submission must not start another paid investigation."""
    override_settings(
        research_webhook_url=HOOK, opencode_password="test", opencode_url=SERVER
    )
    db.record_alert("PGY", "daily", DAY)
    for _ in range(creation_failures):
        http_mock.post(API, status=503)
    http_mock.post(API, json={"data": {"id": "ses_test", "agent": "build"}})
    http_mock.post(API + "/ses_test/prompt", body=requests.ReadTimeout())
    http_mock.get(API + "/ses_test/message", json={"data": [{"type": "user"}]})

    for attempt in range(creation_failures + 2):
        work_once(100 + 150 * attempt)

    assert [call.request.url for call in http_mock.calls] == [
        *([API] * (creation_failures + 1)),
        API + "/ses_test/prompt",
        API + "/ses_test/message",
    ]


@pytest.fixture
def delayed_job(override_settings, http_mock):
    """Queue one alert and script an interim update plus requested final answers."""
    override_settings(
        research_webhook_url=HOOK, opencode_password="test", opencode_url=SERVER
    )
    db.record_alert("PGY", "daily", DAY)
    db.record_alert("PGY", "daily", DAY)
    assert not http_mock.calls
    http_mock.post(API, json={"data": {"id": "ses_test", "agent": "build"}})
    http_mock.post(API + "/ses_test/prompt", json={"data": {}})
    idle = {"type": "idle", "outcome": "succeeded"}
    http_mock.get(
        API + "/ses_test/message",
        json={
            "data": [
                idle,
                {
                    "type": "assistant",
                    "agent": "build",
                    "finish": "tool-calls",
                    "content": [{"type": "text", "text": "Working"}],
                },
            ]
        },
    )

    def _finish(*texts: str) -> None:
        for text in texts:
            http_mock.get(
                API + "/ses_test/message",
                json={
                    "data": [
                        idle,
                        {
                            "type": "assistant",
                            "agent": "build",
                            "finish": "stop",
                            "content": [{"type": "text", "text": text}],
                        },
                    ]
                },
            )

    return _finish


def test_delayed_research(delayed_job, http_mock):
    """Retry invalid JSON and Discord separately without rerunning research."""
    delayed_job("not JSON", json.dumps(REPORT))
    http_mock.post(HOOK, status=503)
    http_mock.post(HOOK, status=204)

    for now in range(100, 800, 100):
        work_once(now)

    calls = [call.request for call in http_mock.calls]
    assert [call.url for call in calls] == [
        API,
        API + "/ses_test/prompt",
        API + "/ses_test/message",
        API + "/ses_test/message",
        API + "/ses_test/message",
        HOOK,
        HOOK,
    ]
    session = json.loads(calls[0].body)
    assert session["agent"] == "build"
    assert session["model"] == MODEL
    assert session["location"]["directory"] == "/home/major/research-desk"
    prompt = json.loads(calls[1].body)["text"]
    assert "volume-catalyst-attribution" in prompt
    assert "PGY" in prompt and "2026-12-11" in prompt
    message = json.loads(calls[-1].body)
    assert calls[-2].body == calls[-1].body
    assert "content" not in message and "flags" not in message
    (embed,) = message["embeds"]
    assert embed == {
        "title": "PGY · Daily HVC",
        "color": 0xE74C3C,
        "description": (
            "**95% — Russell inclusion**\n"
            "\n"
            "🥇 95% ▰▰▰▰▰▰▰▰▰▱ Russell inclusion\n"
            "🥈 30% ▰▰▰▱▱▱▱▱▱▱ Passive rebalancing\n"
            "🥉 20% ▰▰▱▱▱▱▱▱▱▱ Quarter-end flows\n"
            "\n"
            "Follow-through: RBC raised its target to $57."
        ),
    }
    assert "fields" not in embed
    assert "Below the 3x threshold" not in str(message)
    assert "Index notice" not in str(message)
    assert "Index rebalance." not in str(message)
    assert message["allowed_mentions"] == {"parse": []}
    assert "Authorization" not in calls[-1].headers


@pytest.mark.parametrize(
    "changes",
    [
        {"symbol": "pgy"},
        {"session": "12/11/2026"},
        {"catalysts_ranked": REPORT["catalysts_ranked"] * 2},
        {"catalysts_ranked": [REPORT["catalysts_ranked"][1]]},
        {"catalysts_ranked": [REPORT["catalysts_ranked"][0] | {"confidence_pct": 101}]},
        {"volume_context": REPORT["volume_context"] | {"volume": "6230000"}},
        {"volume_context": REPORT["volume_context"] | {"hvc_qualified": "no"}},
        {"follow_through_after_volume_day": {}},
    ],
)
def test_invalid_report_never_posts(delayed_job, http_mock, changes):
    """Stop after three retries without ever forwarding the raw skill text."""
    delayed_job(json.dumps(REPORT | changes))
    for now in range(100, 2000, 100):
        work_once(now)
    urls = [call.request.url for call in http_mock.calls]
    assert HOOK not in urls
    assert urls.count(API + "/ses_test/message") == 5


def test_timeout_releases_capacity(override_settings, http_mock):
    """Two slow sessions must not permanently block a third ticker."""
    override_settings(
        research_webhook_url=HOOK, opencode_password="test", opencode_url=SERVER
    )
    for ticker in ("PGY", "AAPL", "MSFT"):
        db.record_alert(ticker, "weekly", DAY)
        http_mock.post(API, json={"data": {"id": f"ses_{ticker}", "agent": "build"}})
        http_mock.post(f"{API}/ses_{ticker}/prompt", json={"data": {}})

    for now in (1, 2, 3):
        work_once(now)
    assert len(http_mock.calls) == 4
    work_once(3601)
    work_once(3602)
    assert http_mock.calls[-1].request.url == API + "/ses_MSFT/prompt"


@pytest.mark.parametrize("count", [0, 1, 2, 3])
def test_catalyst_count_bounds(count):
    """The skill may return 0-3 catalysts and every count renders."""
    report = Report.model_validate(
        REPORT | {"catalysts_ranked": REPORT["catalysts_ranked"][:count]}
    )
    embed = research_embed("PGY", "daily", report)
    assert embed["title"] == "PGY · Daily HVC"
    assert "fields" not in embed
    if count == 0:
        assert "No ranked catalysts identified." in embed["description"]
    else:
        assert REPORT["catalysts_ranked"][count - 1]["catalyst"] in embed["description"]
    assert "Below the 3x threshold" not in embed["description"]
    assert "qualified" not in embed["description"].lower()


def test_positive_close_uses_up_badge():
    """Positive sessions get a green badge without repeating price details."""
    report = Report.model_validate(
        REPORT
        | {
            "volume_context": REPORT["volume_context"]
            | {"daily_change_pct": 13.9, "relative_volume": 2.79}
        }
    )
    embed = research_embed("PGY", "daily", report)
    assert embed["title"] == "PGY · Daily HVC"
    assert embed["color"] == 0x2ECC71
    assert embed["description"].startswith("**95% — Russell inclusion**")
    assert "$12.34" not in embed["description"]
    assert "20D avg" not in embed["description"]


def test_validate_report_accepts_empty_catalysts():
    """An empty ranked list is valid evidence of no catalyst candidates."""
    report = validate_report(json.dumps(REPORT | {"catalysts_ranked": []}))
    assert report.catalysts_ranked == []


def test_validate_report_accepts_optional_day_high():
    """Live skill output may include the optional session high."""
    context = REPORT["volume_context"] | {"day_high": 13.1}
    report = validate_report(json.dumps(REPORT | {"volume_context": context}))
    assert report.volume_context.day_high == 13.1
