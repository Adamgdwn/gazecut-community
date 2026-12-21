from __future__ import annotations

import json
import threading
from unittest.mock import Mock

import pytest

from gazecut import describe, publishing_research, subscriptions
from gazecut.publishing_package import (
    PublishingPackageError,
    compose_package,
    readable_transcript,
    timed_speech,
    topic_chapters,
)
from gazecut.publishing_research import (
    ResearchError,
    canonical_video_url,
    parse_video_page,
    validate_saved_sources,
)


@pytest.fixture
def segments():
    return tuple(
        {"start": i * 20.0, "end": i * 20.0 + 18, "text": text}
        for i, text in enumerate(
            (
                "Welcome to camera setup.",
                "Choose a camera.",
                "Now choose sound.",
                "Check the microphone.",
                "Finish and save your recording.",
            )
        )
    )


@pytest.fixture
def package():
    return {
        "description": "Choose a camera, check sound and save a recording. See the complete setup.",
        "key_points": ["Choose your camera", "Check your microphone", "Save your recording"],
        "chapters": [
            {"segment": 0, "title": "Camera setup essentials"},
            {"segment": 2, "title": "Choose and check sound"},
            {"segment": 4, "title": "Save the finished recording"},
        ],
        "hashtags": ["#CameraSetup", "#Sound", "#Recording"],
        "titles": ["Camera and sound setup"],
        "style_notes": (
            "A specific opening and scannable steps match the useful reference structure."
        ),
    }


def test_copy_ready_package_has_real_topics_points_and_hashtags(segments, package):
    description, chapters, notes = compose_package(package, timed_speech(segments, 100), 100)
    assert (
        chapters == "00:00 Camera setup essentials\n00:40 Choose and check sound\n"
        "01:20 Save the finished recording"
    )
    assert "In this video:\n• Choose your camera" in description
    assert "Chapters:\n" + chapters in description
    assert description.endswith("#CameraSetup #Sound #Recording")
    assert len(description) <= 5000 and notes


@pytest.mark.parametrize(
    "invalid",
    [
        [
            {"segment": 1, "title": "Wrong first time"},
            {"segment": 2, "title": "Sound"},
            {"segment": 4, "title": "Save"},
        ],
        [
            {"segment": 0, "title": "Start"},
            {"segment": 4, "title": "Save"},
            {"segment": 2, "title": "Out of order"},
        ],
        [
            {"segment": 0, "title": "Start"},
            {"segment": True, "title": "Bad ID"},
            {"segment": 99, "title": "Invented"},
        ],
        [
            {"segment": 0, "title": "Start"},
            {"segment": 2, "title": "Repeated"},
            {"segment": 4, "title": "Repeated"},
        ],
        [
            {"segment": 0, "title": "Start"},
            {"segment": 2, "title": "Bad\nlabel"},
            {"segment": 4, "title": "Save"},
        ],
        [{"start": 0, "title": "Invented time"}],
    ],
)
def test_invalid_topic_chapters_do_not_replace_a_saved_draft(segments, invalid):
    with pytest.raises(PublishingPackageError):
        topic_chapters(invalid, timed_speech(segments, 100), 100)


def test_chapter_boundaries_include_final_length_and_integer_spacing(segments, package):
    speech = timed_speech(segments, 100)
    with pytest.raises(PublishingPackageError, match="final chapter"):
        topic_chapters(package["chapters"], speech, 89)
    assert topic_chapters([], (), 0) == ""
    assert timed_speech(segments, float("nan")) == ()
    broken = list(segments)
    broken[2] = {**broken[2], "start": 2}
    assert timed_speech(broken, 100) == ()
    assert timed_speech(segments, 50) == ()


def test_final_speech_running_past_the_video_keeps_timed_chapters(segments, package):
    overrun = list(segments)
    overrun[-1] = {**overrun[-1], "end": 104.4}
    speech = timed_speech(overrun, 100)
    assert len(speech) == 5 and speech[-1].end == 100.0
    assert overrun[-1]["end"] == 104.4
    assert topic_chapters(package["chapters"], speech, 100).startswith("00:00 Camera")
    assert timed_speech(overrun, 80) == ()


@pytest.mark.parametrize(
    "field,value",
    [
        ("key_points", []),
        ("key_points", ["Repeat", "repeat"]),
        ("hashtags", ["#Too Many Words"]),
        ("hashtags", ["#Same", "#same"]),
        ("description", "x" * 5001),
        ("description", "<script>"),
        ("style_notes", None),
        ("style_notes", "bad\0notes"),
        ("chapters", None),
    ],
)
def test_package_validation_is_strict(segments, package, field, value):
    package[field] = value
    with pytest.raises(PublishingPackageError):
        compose_package(package, timed_speech(segments, 100), 100)


def test_readable_transcript_only_changes_whitespace(segments):
    original = " ".join(s["text"] for s in segments)
    readable = readable_transcript(original, segments)
    assert "\n\n" in readable
    assert " ".join(readable.split()) == original
    assert readable_transcript("Creator's corrected words", segments) == "Creator's corrected words"


@pytest.mark.parametrize(
    "url",
    [
        "http://www.youtube.com/watch?v=AAAAAAAAAAA",
        "https://localhost/watch?v=AAAAAAAAAAA",
        "https://youtube.com.evil.test/watch?v=AAAAAAAAAAA",
        "https://www.youtube.com@127.0.0.1/watch?v=AAAAAAAAAAA",
        "https://www.youtube.com:443/watch?v=AAAAAAAAAAA",
        "https://www.youtube.com/redirect?q=secret",
        "https://www.youtube.com/watch?v=AAAAAAAAAAA&v=BBBBBBBBBBB",
        "file:///etc/passwd",
    ],
)
def test_research_rejects_non_public_video_destinations(url):
    with pytest.raises(ResearchError):
        canonical_video_url(url)


def test_public_video_links_are_canonical_and_strip_tracking():
    assert (
        canonical_video_url("https://youtu.be/AAAAAAAAAAA?si=tracking")
        == "https://www.youtube.com/watch?v=AAAAAAAAAAA"
    )


def page(video_id="AAAAAAAAAAA", views="12345"):
    payload = {
        "videoDetails": {
            "videoId": video_id,
            "title": "Camera setup tutorial",
            "shortDescription": "A clear opening.\n\nChapters and useful points.",
            "author": "Public creator",
            "viewCount": views,
        },
        "microformat": {"playerMicroformatRenderer": {"publishDate": "2025-01-01"}},
        "playabilityStatus": {"status": "OK"},
    }
    return (
        "<html><script>var ytInitialPlayerResponse = " + json.dumps(payload) + ";</script></html>"
    )


def test_public_metadata_is_independent_of_model_claims():
    video = parse_video_page("https://www.youtube.com/watch?v=AAAAAAAAAAA", page())
    assert video.views == 12345 and video.published_at == "2025-01-01"
    assert video.description.startswith("A clear opening")
    assert "description" not in video.source_record()
    assert validate_saved_sources([video.source_record()]) == (video.source_record(),)
    with pytest.raises(ResearchError):
        parse_video_page("https://www.youtube.com/watch?v=BBBBBBBBBBB", page())
    with pytest.raises(ResearchError):
        parse_video_page(video.url, "<html>Consent or unavailable</html>")
    with pytest.raises(ResearchError):
        parse_video_page(video.url, page(views="model guessed 100K"))


def test_research_uses_public_topic_only_and_ranks_verified_sample(monkeypatch):
    ids = ("AAAAAAAAAAA", "BBBBBBBBBBB", "CCCCCCCCCCC", "DDDDDDDDDDD")
    urls = [f"https://www.youtube.com/watch?v={video_id}" for video_id in ids]
    generate = Mock(return_value=json.dumps({"candidates": urls}))
    monkeypatch.setattr(subscriptions, "generate_subscription_text", generate)
    counts = dict(zip(urls, [10, 400, 200, 100], strict=True))
    monkeypatch.setattr(
        publishing_research,
        "fetch_video_reference",
        lambda url, cancel: parse_video_page(url, page(url[-11:], str(counts[url]))),
    )
    bundle = publishing_research.research_video_styles(
        "chatgpt_subscription", "chosen", "camera setup"
    )
    assert [v.views for v in bundle.videos] == [400, 200, 100]
    assert "not a global ranking" in bundle.notice
    assert json.loads(generate.call_args.args[3]) == {"public_topic": "camera setup"}
    assert generate.call_args.kwargs["web_research"] is True


def test_research_failure_never_silently_generates_without_research(monkeypatch):
    generate = Mock(
        return_value=json.dumps(
            {"candidates": [f"https://www.youtube.com/watch?v={i * 11}" for i in "ABC"]}
        )
    )
    monkeypatch.setattr(subscriptions, "generate_subscription_text", generate)
    monkeypatch.setattr(
        publishing_research, "fetch_video_reference", Mock(side_effect=ResearchError("blocked"))
    )
    provider = describe.detect_provider(force_provider="chatgpt_subscription")
    with pytest.raises(describe.DescribeError, match="only 0 public page"):
        describe.generate_publishing_text(
            "Private reviewed speech",
            provider,
            confirmed_destination=provider.base_url,
            research_topic="public camera setup",
            complete_package=True,
        )
    assert generate.call_count == 1
    assert "Private reviewed speech" not in generate.call_args.args[3]


def test_pipeline_keeps_search_separate_and_validates_complete_package(
    monkeypatch, segments, package
):
    sources = tuple(
        parse_video_page(f"https://www.youtube.com/watch?v={i * 11}", page(i * 11)) for i in "ABC"
    )
    bundle = publishing_research.ResearchBundle(sources, "Compared three public examples.")
    research = Mock(return_value=bundle)
    monkeypatch.setattr(publishing_research, "research_video_styles", research)
    generate = Mock(return_value=json.dumps(package))
    monkeypatch.setattr(subscriptions, "generate_subscription_text", generate)
    provider = describe.detect_provider(force_provider="chatgpt_subscription")
    output = describe.generate_publishing_text(
        "Private reviewed camera and microphone speech",
        provider,
        confirmed_destination=provider.base_url,
        research_topic="camera setup",
        segments=segments,
        duration_seconds=100,
        complete_package=True,
    )
    assert research.call_args.args == (provider.name, provider.model, "camera setup")
    assert "web_research" not in generate.call_args.kwargs
    sent = json.loads(generate.call_args.args[3].split("\n", 1)[1])
    assert sent["transcript"].startswith("Private")
    assert sent["timed_speech"][2]["start"] == 40
    assert len(output.research_sources) == 3 and output.chapters in output.description
    assert "description" not in output.research_sources[0]


def test_cancel_and_consent_precede_every_provider_request(monkeypatch):
    generate = Mock(side_effect=AssertionError("No request"))
    monkeypatch.setattr(subscriptions, "generate_subscription_text", generate)
    provider = describe.detect_provider(force_provider="chatgpt_subscription")
    with pytest.raises(describe.DescribeError, match="confirm"):
        describe.generate_publishing_text("Private", provider, research_topic="public topic")
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(describe.DescribeError, match="cancelled"):
        describe.generate_publishing_text(
            "Private",
            provider,
            confirmed_destination=provider.base_url,
            research_topic="public topic",
            cancel=cancel,
        )
    generate.assert_not_called()


@pytest.mark.parametrize("preset", ["chatgpt_subscription", "claude_subscription"])
def test_research_requires_actual_successful_tool_trace(preset):
    with pytest.raises(subscriptions.SubscriptionError, match="verifiable"):
        subscriptions._research_response(
            preset, json.dumps({"type": "result", "result": '{"candidates":[]}'})
        )
    if preset == "chatgpt_subscription":
        events = [
            {"type": "item.completed", "item": {"type": "web_search"}},
            {
                "type": "item.completed",
                "item": {"type": "agent_message", "text": '{"candidates":[]}'},
            },
        ]
    else:
        events = [
            {
                "type": "assistant",
                "message": {
                    "content": [{"type": "tool_use", "id": "search-1", "name": "WebSearch"}]
                },
            },
            {
                "type": "user",
                "message": {
                    "content": [
                        {"type": "tool_result", "tool_use_id": "search-1", "content": "results"}
                    ]
                },
            },
            {"type": "result", "result": '{"candidates":[]}'},
        ]
    assert (
        subscriptions._research_response(preset, "\n".join(map(json.dumps, events)))
        == '{"candidates":[]}'
    )
