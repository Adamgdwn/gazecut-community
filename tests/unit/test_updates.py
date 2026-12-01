import json
from email.message import Message
from types import SimpleNamespace

import pytest

from gazecut import updates


def feed(version="0.1.0b5", **fields):
    return json.dumps(
        {
            "schema_version": 1,
            "application_version": version,
            "platforms": ["windows-x64", "linux-x86_64", "macos-arm64"],
            **fields,
        }
    ).encode()


@pytest.mark.parametrize(
    ("current", "latest", "state"),
    [
        ("0.1.0b4", "0.1.0b5", "available"),
        ("0.1.0b5", "0.1.0b5", "current"),
        ("0.1.0b6", "0.1.0b5", "ahead"),
        ("0.1.0b9", "0.1.0b10", "available"),
        ("0.1.0b5", "0.1.0rc1", "available"),
        ("0.1.0rc1", "0.1.0", "available"),
        ("0.9.0", "0.10.0", "available"),
    ],
)
def test_update_versions_follow_release_order(current, latest, state):
    result = updates.interpret_update_feed(
        feed(latest), current_version=current, target="windows-x64"
    )
    assert result.state == state


def test_source_build_and_unsupported_machine_are_never_called_up_to_date():
    assert (
        updates.interpret_update_feed(feed(), target="windows-x64", source_build=True).state
        == "source"
    )
    assert updates.interpret_update_feed(feed(), target=None).state == "unsupported"


@pytest.mark.parametrize(
    "payload",
    [
        b"<html>error</html>",
        b"[]",
        b"null",
        b"\xff",
        b"{" * 2000,
        b"x" * (updates.MAX_FEED_BYTES + 1),
        feed("<script>private</script>"),
        feed(platforms=["unknown"]),
        feed(platforms=[1]),
        feed(schema_version=True),
        feed(platforms=[]),
        feed(application_version=12),
    ],
)
def test_invalid_metadata_returns_safe_actionable_error(payload):
    with pytest.raises(updates.UpdateCheckError, match="official update guide") as caught:
        updates.interpret_update_feed(payload, target="windows-x64")
    assert "private" not in str(caught.value)


def test_network_check_is_bounded_fixed_origin_and_sends_no_user_data(monkeypatch):
    calls = []

    class Response:
        status = 200
        sent = False
        headers = Message()
        headers["Content-Type"] = "application/json"

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def read1(self, size):
            assert 0 < size <= updates.MAX_FEED_BYTES + 1
            if self.sent:
                return b""
            self.sent = True
            return feed()

    def open_request(request, *, timeout):
        calls.append(request)
        assert timeout == 5
        assert request.full_url == "https://gazecut.com/updates.json"
        assert request.data is None
        assert request.get_method() == "GET"
        assert set(dict(request.header_items())) == {"Accept", "User-agent"}
        return Response()

    def opener(handler):
        assert handler.redirect_request(None, None, 302, "", {}, "https://evil.invalid") is None
        return SimpleNamespace(open=open_request)

    monkeypatch.setattr(updates, "build_opener", opener)
    monkeypatch.setattr(updates, "platform_target", lambda: "windows-x64")
    assert updates.check_for_updates().state == "source"
    assert len(calls) == 1


def test_network_failure_does_not_expose_raw_error(monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("private proxy credentials")

    monkeypatch.setattr(updates, "platform_target", lambda: "windows-x64")
    monkeypatch.setattr(updates, "build_opener", lambda *_: SimpleNamespace(open=fail))
    with pytest.raises(updates.UpdateCheckError, match="nothing was changed") as caught:
        updates.check_for_updates()
    assert "private proxy" not in str(caught.value)


@pytest.mark.parametrize("failure", ["html", "oversized", "slow"])
def test_unusable_network_responses_do_not_claim_the_app_is_current(monkeypatch, failure):
    class Response:
        status = 200
        headers = Message()
        headers["Content-Type"] = "text/html" if failure == "html" else "application/json"

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def read1(self, size):
            return b"x" * size

    times = iter([0, 6])
    if failure == "slow":
        monkeypatch.setattr(updates.time, "monotonic", lambda: next(times))
    monkeypatch.setattr(updates, "platform_target", lambda: "windows-x64")
    monkeypatch.setattr(
        updates, "build_opener", lambda *_: SimpleNamespace(open=lambda *_, **__: Response())
    )
    with pytest.raises(updates.UpdateCheckError, match="official update guide"):
        updates.check_for_updates()
