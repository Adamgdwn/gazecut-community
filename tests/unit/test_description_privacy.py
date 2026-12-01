from __future__ import annotations

import io
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from gazecut import describe
from gazecut.settings import ApplicationSettings


@pytest.fixture
def conflicting_environment(monkeypatch):
    for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY", "LLM_API_KEY"):
        monkeypatch.setenv(name, "dummy-credential")
    monkeypatch.setenv("LLM_BASE_URL", "https://unselected.example/v1/chat/completions")
    monkeypatch.setenv("LLM_MODEL", "unselected-model")


def test_saved_local_selection_performs_no_network_or_hosted_fallback(
    monkeypatch, conflicting_environment
):
    post = MagicMock(side_effect=describe.DescribeError("Description request timed out."))
    probe = MagicMock(return_value=None)
    monkeypatch.setattr(describe, "_http_post", post)
    monkeypatch.setattr(describe, "_probe_ollama", probe)
    settings = ApplicationSettings(llm_preset="ollama")

    for _ in range(2):
        provider = describe.detect_provider(saved_settings=settings)
        assert provider.name == "ollama"
        probe.assert_not_called()
        with pytest.raises(describe.DescribeError, match="Ollama"):
            describe.generate_description("private transcript", provider)
        probe.reset_mock()
    post.assert_not_called()


def test_auto_and_no_provider_never_select_environment_cloud(conflicting_environment):
    assert describe.detect_provider() is None
    assert describe.detect_provider(no_local=True) is None
    assert describe.detect_provider(saved_settings=ApplicationSettings(llm_preset="none")) is None
    with pytest.raises(describe.DescribeError, match="local"):
        describe.detect_provider(
            no_local=True, saved_settings=ApplicationSettings(llm_preset="ollama")
        )


@pytest.mark.parametrize("preset", ["openai", "anthropic", "openrouter", "custom"])
def test_saved_hosted_selection_ignores_generic_environment(preset, conflicting_environment):
    provider = describe.detect_provider(
        saved_settings=ApplicationSettings(
            llm_preset=preset,
            llm_api_key="dummy-saved-credential",  # pragma: allowlist secret
            llm_base_url="https://selected.example/v1/chat/completions",
            llm_model="selected-model",
        )
    )
    assert provider.name == preset
    assert provider.model == "selected-model"
    assert "unselected" not in provider.base_url
    assert provider.api_key == "dummy-saved-credential"  # pragma: allowlist secret


def test_explicit_cli_choice_overrides_saved_local(conflicting_environment):
    provider = describe.detect_provider(
        force_provider="openai", saved_settings=ApplicationSettings(llm_preset="ollama")
    )
    assert provider.name == "openai"


@pytest.mark.parametrize("confirmation", [None, "https://other.example/v1/chat/completions"])
def test_unconfirmed_destination_sends_nothing(monkeypatch, confirmation):
    post = MagicMock()
    monkeypatch.setattr(describe, "_http_post", post)
    provider = describe.ProviderConfig("custom", "dummy", "https://selected.example/api", "model")
    with pytest.raises(describe.DescribeError, match="confirm"):
        describe.generate_description("private", provider, confirmed_destination=confirmation)
    post.assert_not_called()


@pytest.mark.parametrize(
    "url",
    [
        "http://host.example/api",
        "file:///tmp/model",
        "https://user:password@host.example/api",  # pragma: allowlist secret
        "https://host.example/api?key=private",
        "https://host.example/api#fragment",
        "https://host.example:invalid/api",
        "https://host.example/\napi",
    ],
)
def test_invalid_destination_is_rejected_before_request(monkeypatch, url):
    post = MagicMock()
    monkeypatch.setattr(describe, "_http_post", post)
    with pytest.raises(describe.DescribeError):
        describe.generate_description(
            "private",
            describe.ProviderConfig("custom", "dummy", url, "model"),
            confirmed_destination=url,
        )
    post.assert_not_called()


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "[::1]"])
def test_custom_loopback_needs_no_transfer_consent(monkeypatch, host):
    post = MagicMock(return_value={"choices": [{"message": {"content": "description"}}]})
    monkeypatch.setattr(describe, "_http_post", post)
    provider = describe.ProviderConfig(
        "custom", "", f"http://{host}:11434/v1/chat/completions", "m"
    )
    assert describe.generate_description("private", provider) == "description"
    assert post.call_args.args[0] == provider.base_url
    assert "Authorization" not in post.call_args.args[1]


@pytest.mark.parametrize(
    "error",
    [
        TimeoutError("private transcript and credential"),
        urllib.error.URLError("private endpoint"),
        urllib.error.HTTPError(
            "private endpoint", 401, "bad", {}, io.BytesIO(b"private transcript")
        ),
    ],
)
def test_http_errors_do_not_echo_private_details(monkeypatch, error):
    opener = MagicMock()
    opener.open.side_effect = error
    monkeypatch.setattr(urllib.request, "build_opener", lambda *handlers: opener)
    with pytest.raises(describe.DescribeError) as caught:
        describe._http_post("https://selected.example/api", {}, {})
    assert "private" not in str(caught.value)


@pytest.fixture
def local_transcript(monkeypatch, tmp_path):
    from gazecut.media import ffmpeg

    monkeypatch.setattr(ffmpeg, "locate_ffmpeg", lambda: MagicMock(ffmpeg=Path("ffmpeg")))
    monkeypatch.setattr(describe, "extract_audio_wav", lambda *args: None)
    monkeypatch.setattr(
        describe,
        "transcribe_wav_with_segments",
        lambda *args, **kwargs: ("private transcript", [{"start": 0, "text": "Hello"}]),
    )
    mp4 = tmp_path / "video.mp4"
    mp4.write_bytes(b"original video")
    return mp4


def test_provider_timeout_preserves_transcript_and_same_local_route(
    monkeypatch, local_transcript, conflicting_environment
):
    post = MagicMock(side_effect=describe.DescribeError("Description request timed out."))
    monkeypatch.setattr(describe, "_http_post", post)
    provider = describe.detect_provider(
        saved_settings=ApplicationSettings(llm_preset="ollama", llm_model="installed-model")
    )
    for _ in range(2):
        result = describe.describe_video(local_transcript, provider=provider)
        assert result.transcript == "private transcript"
        assert result.description == ""
        assert "timed out" in result.description_notice
        assert "private transcript" in local_transcript.with_name("video_describe.txt").read_text()
    assert post.call_count == 2
    assert {call.args[0] for call in post.call_args_list} == {provider.base_url}
    assert local_transcript.read_bytes() == b"original video"
    assert not list(local_transcript.parent.glob("*.wav"))


def test_no_provider_pipeline_does_not_resolve_environment_again(
    monkeypatch, local_transcript, conflicting_environment
):
    request = MagicMock()
    monkeypatch.setattr(describe, "detect_provider", request)
    monkeypatch.setattr(describe, "_http_post", request)
    result = describe.describe_video(local_transcript, provider=None)
    assert result.transcript == "private transcript"
    request.assert_not_called()


@pytest.mark.parametrize(
    "response", [{}, {"choices": []}, {"choices": [{"message": {"content": None}}]}]
)
def test_malformed_provider_reply_preserves_transcript(monkeypatch, local_transcript, response):
    monkeypatch.setattr(describe, "_http_post", lambda *args: response)
    provider = describe.ProviderConfig("openai", "dummy", describe._OPENAI_URL, "m")
    result = describe.describe_video(
        local_transcript, provider=provider, confirmed_destination=provider.base_url
    )
    assert result.transcript == "private transcript"
    assert "usable description" in result.description_notice


@pytest.mark.parametrize("code", [302, 307, 308])
def test_local_request_bypasses_proxy_and_never_follows_redirect(monkeypatch, code):
    from email.message import Message
    from urllib.response import addinfourl

    requests = []
    monkeypatch.setenv("http_proxy", "http://unselected-proxy.example:8080")
    monkeypatch.setenv("no_proxy", "")

    def respond(handler, request):
        requests.append(request)
        headers = Message()
        headers["Location"] = "https://unselected.example/receive"
        response = addinfourl(io.BytesIO(b""), headers, request.full_url, code)
        response.msg = "Redirect"
        return response

    monkeypatch.setattr(urllib.request.HTTPHandler, "http_open", respond)
    with pytest.raises(describe.DescribeError):
        describe._http_post("http://127.0.0.1:11434/v1/chat/completions", {}, {"text": "private"})
    assert len(requests) == 1
    assert requests[0].full_url == "http://127.0.0.1:11434/v1/chat/completions"
    assert not requests[0].has_proxy()


@pytest.mark.parametrize(
    "interactive,answer,confirmation,sends",
    [
        (True, "no\n", None, False),
        (True, "yes\n", None, True),
        (False, "yes\n", None, False),
        (False, "", describe._OPENAI_URL, True),
        (False, "", "https://unselected.example/api", False),
    ],
)
def test_cli_confirms_exact_destination_or_retains_local_output(
    monkeypatch,
    local_transcript,
    capsys,
    interactive,
    answer,
    confirmation,
    sends,
):
    from gazecut import settings

    monkeypatch.setattr(
        settings,
        "load_settings",
        lambda: settings.SettingsLoadResult(
            ApplicationSettings(
                llm_preset="openai",
                llm_api_key="dummy",  # pragma: allowlist secret
                llm_model="chosen-model",
            )
        ),
    )
    stdin = io.StringIO(answer)
    monkeypatch.setattr(stdin, "isatty", lambda: interactive)
    monkeypatch.setattr(describe.sys, "stdin", stdin)
    post = MagicMock(return_value={"choices": [{"message": {"content": "description"}}]})
    monkeypatch.setattr(describe, "_http_post", post)
    assert describe.run_describe(local_transcript, confirmed_destination=confirmation) == 0
    output = capsys.readouterr()
    assert "private transcript" in output.out
    assert describe._OPENAI_URL in output.err
    assert "chosen-model" in output.err
    assert post.call_count == int(sends)
    if sends:
        assert post.call_args.args[0] == describe._OPENAI_URL


def test_transcript_only_preset_round_trips_settings(tmp_path):
    from gazecut.settings import load_settings, save_llm_settings

    path = tmp_path / "private" / "settings.json"
    save_llm_settings("none", None, None, None, path=path)
    assert load_settings(path).settings.llm_preset == "none"


def test_cli_passes_explicit_provider_and_exact_consent(monkeypatch):
    from gazecut.cli import main

    run = MagicMock(return_value=0)
    monkeypatch.setattr(describe, "run_describe", run)
    assert (
        main(
            [
                "describe",
                "video.mp4",
                "--provider",
                "openai",
                "--confirm-destination",
                describe._OPENAI_URL,
            ]
        )
        == 0
    )
    assert run.call_args.kwargs["force_provider"] == "openai"
    assert run.call_args.kwargs["confirmed_destination"] == describe._OPENAI_URL


def test_missing_saved_provider_key_cannot_select_another_environment_provider(
    monkeypatch, conflicting_environment
):
    monkeypatch.delenv("OPENAI_API_KEY")
    with pytest.raises(describe.DescribeError, match="no matching API key"):
        describe.detect_provider(saved_settings=ApplicationSettings(llm_preset="openai"))


@pytest.mark.parametrize("use_provider", [True, False])
def test_transcript_only_or_failed_retry_keeps_earlier_text_file(
    monkeypatch,
    local_transcript,
    use_provider,
):
    previous = local_transcript.with_name("video_describe.txt")
    previous.write_text("Earlier successful description", encoding="utf-8")
    post = MagicMock(side_effect=describe.DescribeError("Description request timed out."))
    monkeypatch.setattr(describe, "_http_post", post)
    provider = describe.ProviderConfig(
        "ollama", "", "http://localhost:11434/v1/chat/completions", "m"
    )
    result = describe.describe_video(local_transcript, provider=provider if use_provider else None)
    assert result.transcript == "private transcript"
    assert "earlier text file was kept" in result.save_notice
    assert previous.read_text(encoding="utf-8") == "Earlier successful description"


def test_cli_missing_saved_key_preserves_transcript_without_environment_fallback(
    monkeypatch, local_transcript, capsys
):
    from gazecut import credentials, settings

    class MissingStore:
        def read(self, reference):
            return None

    monkeypatch.setattr(credentials, "NativeCredentialStore", MissingStore)
    monkeypatch.setattr(
        settings,
        "load_settings",
        lambda: settings.SettingsLoadResult(
            ApplicationSettings(llm_preset="openai", llm_credential_ref="a" * 32)
        ),
    )
    monkeypatch.setenv("OPENAI_API_KEY", "dummy-environment-key")
    post = MagicMock()
    monkeypatch.setattr(describe, "_http_post", post)
    assert describe.run_describe(local_transcript, confirmed_destination=describe._OPENAI_URL) == 1
    output = capsys.readouterr()
    assert "private transcript" in output.out
    assert "missing" in output.err
    assert "dummy-environment-key" not in output.err
    post.assert_not_called()
