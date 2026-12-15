"""Exercise the durable research queue without contacting either service."""

import json
from dataclasses import replace
from datetime import date

import pytest
import requests

from hvcwatch import db
from hvcwatch.config import Settings
from hvcwatch.report import research_embed, validate_report
from hvcwatch.research import work_once
from tests.helpers import WEBHOOK_URL

HOOK = "https://discord.com/api/webhooks/222/context"
SERVER = "https://opencode.example.org"
API = SERVER + "/api/session"
DAY = date(2026, 12, 11)
SOURCE = "https://www.example.org/indices.pdf"
REPORT = {
    "classification": "possible_explanation",
    "confidence": "moderate",
    "catalyst": "Russell inclusion",
    "summary": "The close fits rebalancing.",
    "evidence": ["6.23M shares at the close"],
    "uncertainties": ["Buyer unknown"],
    "sources": [{"title": "Index additions [PGY]", "url": SOURCE}],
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
    http_mock.post(API, json={"data": {"id": "ses_test", "agent": "research-director"}})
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
def delayed_job(override_settings, http_mock, request):
    """Queue one alert and let the director go idle before the final answer."""
    override_settings(
        research_webhook_url=HOOK, opencode_password="test", opencode_url=SERVER
    )
    db.record_alert("PGY", "daily", DAY)
    db.record_alert("PGY", "daily", DAY)
    assert not http_mock.calls
    http_mock.post(API, json={"data": {"id": "ses_test", "agent": "research-director"}})
    http_mock.post(API + "/ses_test/prompt", json={"data": {}})
    idle = {"type": "idle", "outcome": "succeeded"}
    marker = getattr(request, "param", "HVC_FINAL:")
    for text in [
        "Waiting for HVC_FINAL:",
        f"{marker} Russell inclusion [Index]({SOURCE})",
    ]:
        http_mock.get(
            API + "/ses_test/message",
            json={
                "data": [
                    idle,
                    {
                        "type": "assistant",
                        "agent": "research-director",
                        "finish": "stop",
                        "content": [{"type": "text", "text": text}],
                    },
                ]
            },
        )


@pytest.mark.parametrize("delayed_job", ["HVC_FINAL:", "# HVC_FINAL:"], indirect=True)
def test_delayed_research(delayed_job, http_mock):
    """Retry malformed extraction and Discord separately without rerunning research."""
    generate = API + "/ses_test/generate"
    http_mock.post(generate, json={"data": {"text": "not JSON"}})
    http_mock.post(generate, json={"data": {"text": json.dumps(REPORT)}})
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
        generate,
        API + "/ses_test/message",
        generate,
        HOOK,
        HOOK,
    ]
    session = json.loads(calls[0].body)
    assert session["agent"] == "research-director"
    assert session["location"]["directory"] == "/home/major/research-desk"
    assert "2026-12-11" in json.loads(calls[1].body)["text"]
    message = json.loads(calls[-1].body)
    assert calls[-2].body == calls[-1].body
    assert "content" not in message and "flags" not in message
    (embed,) = message["embeds"]
    assert "PGY" in embed["title"] and "2026-12-11" in embed["title"]
    assert "Possible explanation" in embed["title"]
    assert embed["color"] == 0xF1C40F
    assert "Russell inclusion" in embed["description"]
    assert REPORT["summary"] in embed["description"]
    fields = {item["name"]: item["value"] for item in embed["fields"]}
    assert fields["Confidence"] == "Moderate"
    assert "6.23M" in fields["Evidence"]
    assert "Buyer unknown" in fields["Uncertainties"]
    assert fields["Sources"] == rf"[Index additions \[PGY\]]({SOURCE})"
    assert message["allowed_mentions"] == {"parse": []}
    assert "Authorization" not in calls[-1].headers


@pytest.mark.parametrize(
    "changes",
    [
        {"classification": "probably"},
        {"confidence": 42},
        {"summary": "x" * 1000},
        {"sources": [{"title": "Uncited", "url": SOURCE[:-1]}]},
        {"classification": "unexplained", "uncertainties": ["Price lookup failed"]},
    ],
)
def test_invalid_report_never_posts(delayed_job, http_mock, changes):
    """Stop after three retries without ever forwarding the raw director text."""
    generate = API + "/ses_test/generate"
    http_mock.post(generate, json={"data": {"text": json.dumps(REPORT | changes)}})
    for now in range(200, 2000, 200):
        work_once(now)
    urls = [call.request.url for call in http_mock.calls]
    assert HOOK not in urls
    assert urls.count(generate) == 4


def test_timeout_releases_capacity(override_settings, http_mock):
    """Two slow sessions must not permanently block a third ticker."""
    override_settings(
        research_webhook_url=HOOK, opencode_password="test", opencode_url=SERVER
    )
    for ticker in ("PGY", "AAPL", "MSFT"):
        db.record_alert(ticker, "weekly", DAY)
        http_mock.post(
            API, json={"data": {"id": f"ses_{ticker}", "agent": "research-director"}}
        )
        http_mock.post(f"{API}/ses_{ticker}/prompt", json={"data": {}})

    for now in (1, 2, 3):
        work_once(now)
    assert len(http_mock.calls) == 4
    work_once(3601)
    work_once(3602)
    assert http_mock.calls[-1].request.url == API + "/ses_MSFT/prompt"


def test_long_source_titles_keep_complete_urls():
    """Real index notices exceed 40 characters, but the field must fit Discord."""
    sources = [
        {
            "title": "Nasdaq reconstitution closing-cross notice " + "📈" * 50,
            "url": f"https://example.org/{n}" + "a" * 199,
        }
        for n in range(3)
    ]
    original = "\n".join(source["url"] for source in sources)
    report = validate_report(json.dumps(REPORT | {"sources": sources}), original)
    value = research_embed("PGY", report)["fields"][-1]["value"]
    assert len(value.encode("utf-16-le")) // 2 <= 1024
    assert all(source["url"] in value for source in sources)
