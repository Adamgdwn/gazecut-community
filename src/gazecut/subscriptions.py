"""Subscription-only publishing requests through provider-owned sign-in components.

Provider components own their login and credentials. GazeCut never reads tokens,
imports API keys or falls back to another billing route. Explicit public-topic
research may enable web search only, separately from private-text drafting.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import suppress
from enum import StrEnum
from pathlib import Path

from gazecut.application_directories import ensure_private_application_directory
from gazecut.subscription_components import (
    SubscriptionError,
    component_target,
    managed_subscription_helper,
    native_component_matches,
)

SUBSCRIPTION_ROUTES = {
    "claude_subscription": (
        "Claude subscription",
        "claude",
        "https://api.anthropic.com/v1/messages",
        "sonnet",
    ),
    "chatgpt_subscription": (
        "ChatGPT subscription",
        "codex",
        "https://chatgpt.com",
        "gpt-6-sol",
    ),
}
MAX_OUTPUT_BYTES = 1_000_000
logger = logging.getLogger("gazecut.subscriptions")

# A failed component is described by category only. Its text can echo the
# reviewed transcript or research results, so it is never logged or shown.
_FAILURE_PATTERNS = (
    (
        "helper version",
        r"unexpected argument|unrecognized (?:option|argument)|unknown (?:option|flag|argument|"
        r"feature)|invalid value for|no such (?:option|subcommand)",
    ),
    (
        "model",
        r"invalid model|model\b.{0,60}\b(?:not found|not supported|unsupported|invalid|"
        r"unavailable|does not exist|not available)",
    ),
    (
        "usage limit",
        r"usage limit|rate.?limit|quota|too many requests|\b429\b|limit reached|hit your limit",
    ),
    (
        "sign-in",
        r"not logged in|log ?in again|please (?:log|sign) ?in|unauthori[sz]ed|\b401\b|"
        r"authenticat|expired",
    ),
    (
        "network",
        r"network|connection (?:refused|reset|error)|could not resolve|getaddrinfo|ECONN|offline",
    ),
)
FAILURE_REASONS = {
    "helper version": (
        "the sign-in component did not accept GazeCut's request and may be out of date. "
        "Choose Set up sign-in in AI Description Settings to refresh it"
    ),
    "model": "the selected model was not accepted. Check the model in AI Description Settings",
    "usage limit": "the subscription reported a usage limit. Wait for it to reset, then retry",
    "sign-in": (
        "the sign-in needs renewing. Choose Connect subscription in AI Description Settings"
    ),
    "network": "the service could not be reached. Check the internet connection and retry",
    "unspecified": "the sign-in component did not give a recognisable reason",
}


def failure_category(output: str, error: str) -> str:
    """Classify a failed component run without retaining any of its text.

    Only the component's error stream and its explicit error events are read,
    never ordinary results, which may contain searched pages or drafted text.
    """
    parts = [error[-20_000:]]
    for line in output.splitlines()[-200:]:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        item = event.get("item")
        if event.get("type") in ("error", "turn.failed"):
            parts.append(json.dumps(event)[:4000])
        elif isinstance(item, dict) and item.get("type") == "error":
            parts.append(str(item.get("message", ""))[:4000])
        elif event.get("type") == "result" and event.get("is_error"):
            parts.append(str(event.get("result", ""))[:4000])
    text = "\n".join(parts)
    for category, pattern in _FAILURE_PATTERNS:
        if re.search(pattern, text, re.IGNORECASE):
            return category
    return "unspecified"


class SubscriptionConnection(StrEnum):
    EXISTING_LOGIN = "existing_login"
    NEW_LOGIN = "new_login"


def subscription_environment() -> dict[str, str]:
    # An allowlist prevents inherited API keys, alternate gateways, billing
    # overrides and agent-launch configuration from changing the selected route.
    allowed = {
        "PATH",
        "HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMFILES",
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
        "TEMP",
        "TMP",
        "TMPDIR",
        "DISPLAY",
        "WAYLAND_DISPLAY",
        "XAUTHORITY",
        "XDG_RUNTIME_DIR",
        "DBUS_SESSION_BUS_ADDRESS",
        "LANG",
        "LC_ALL",
        "USER",
        "LOGNAME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_CURRENT_DESKTOP",
    }
    environment = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    environment.update(
        {
            "DISABLE_TELEMETRY": "1",
            "DISABLE_ERROR_REPORTING": "1",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "CLAUDE_CODE_SAFE_MODE": "1",
            "CLAUDE_CODE_SKIP_PROMPT_HISTORY": "1",
            "DISABLE_AUTOUPDATER": "1",
            "OMP_NUM_THREADS": "1",
        }
    )
    return environment


def _is_native(path: Path) -> bool:
    try:
        return native_component_matches(path, component_target())
    except SubscriptionError:
        return False


def find_subscription_helper(preset: str) -> Path:
    managed = managed_subscription_helper(preset)
    if managed is not None:
        return managed
    _, name, _, _ = SUBSCRIPTION_ROUTES[preset]
    executable = name + (".exe" if sys.platform == "win32" else "")
    roots = [Path(getattr(sys, "_MEIPASS", Path(__file__).parent)) / "subscription-helpers"]
    candidates = [root / name / executable for root in roots]
    found = shutil.which(executable)
    if found:
        candidates.append(Path(found).resolve())
    home = Path.home()
    candidates.extend([home / ".local/bin" / executable, home / ".cargo/bin" / executable])
    if name == "codex":
        # Desktop launches often lack shell PATH. Prefer native executables;
        # shell/npm wrappers can reload API secrets after environment filtering.
        patterns = (
            ".vscode/extensions/openai.chatgpt-*/bin/*/" + executable,
            ".nvm/versions/node/*/lib/node_modules/@openai/codex*/vendor/*/codex/" + executable,
            "AppData/Roaming/npm/node_modules/@openai/codex*/vendor/*/codex/" + executable,
        )
        for pattern in patterns:
            candidates.extend(sorted(home.glob(pattern), reverse=True))
        for root in (Path("/opt/homebrew/lib/node_modules"), Path("/usr/local/lib/node_modules")):
            candidates.extend(root.glob("@openai/codex*/vendor/*/codex/" + executable))
    for candidate in candidates:
        if _is_native(candidate):
            return candidate.resolve()
    raise SubscriptionError(
        f"The {SUBSCRIPTION_ROUTES[preset][0]} sign-in component is unavailable. "
        "Choose Set up sign-in in AI Description Settings, then Connect subscription. "
        "GazeCut has not selected local AI or API billing."
    )


def _stop(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                capture_output=True,
                timeout=5,
                check=False,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except (OSError, subprocess.TimeoutExpired):
            process.kill()
    else:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
    try:
        process.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        if sys.platform == "win32":
            process.kill()
        else:
            os.killpg(process.pid, signal.SIGKILL)
        process.communicate(timeout=5)


def _run(
    arguments: list[str],
    *,
    timeout: float,
    input_text: str = "",
    cancel: threading.Event | None = None,
) -> tuple[int, str, str]:
    if len(input_text.encode("utf-8")) > MAX_OUTPUT_BYTES:
        raise SubscriptionError("The reviewed text is too large for this request. No text sent.")
    with tempfile.TemporaryDirectory(prefix="gazecut-subscription-") as directory:
        root = Path(directory)
        ensure_private_application_directory(root)
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
            try:
                process = subprocess.Popen(
                    arguments,
                    cwd=root,
                    env=subscription_environment(),
                    stdin=subprocess.PIPE,
                    stdout=output,
                    stderr=errors,
                    start_new_session=sys.platform != "win32",
                    creationflags=(
                        subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
                        if sys.platform == "win32"
                        else 0
                    ),
                )
            except OSError as exc:
                logger.warning("Subscription component could not start (%s)", type(exc).__name__)
                raise SubscriptionError(
                    "The subscription component could not start. Your review is kept. "
                    "Check the selected connection and try again."
                ) from exc
            deadline = time.monotonic() + timeout
            pending = input_text.encode("utf-8")
            try:
                while True:
                    if cancel is not None and cancel.is_set():
                        raise SubscriptionError(
                            "Subscription request cancelled. Your text is kept."
                        )
                    if time.monotonic() >= deadline:
                        raise SubscriptionError(
                            "The subscription request timed out. Your text is kept; "
                            "GazeCut did not switch to API billing or a local model."
                        )
                    if any(
                        os.fstat(stream.fileno()).st_size > MAX_OUTPUT_BYTES
                        for stream in (output, errors)
                    ):
                        raise SubscriptionError(
                            "The subscription component returned too much output. Text kept."
                        )
                    try:
                        process.communicate(input=pending, timeout=0.2)
                        break
                    except subprocess.TimeoutExpired:
                        pending = None
                if any(
                    os.fstat(stream.fileno()).st_size > MAX_OUTPUT_BYTES
                    for stream in (output, errors)
                ):
                    raise SubscriptionError(
                        "Subscription output exceeded its safe limit. Text kept."
                    )
                output.seek(0)
                errors.seek(0)
                stdout = output.read(MAX_OUTPUT_BYTES).decode("utf-8", "replace")
                stderr = errors.read(MAX_OUTPUT_BYTES).decode("utf-8", "replace")
                if process.returncode != 0:
                    logger.warning(
                        "Subscription component failed (exit code %s, reason: %s)",
                        process.returncode,
                        failure_category(stdout, stderr),
                    )
                return process.returncode, stdout, stderr
            finally:
                _stop(process)


def _codex_base(helper: Path) -> list[str]:
    return [str(helper), "--config", 'forced_login_method="chatgpt"']


def subscription_connected(preset: str, *, helper: Path | None = None) -> bool:
    helper = helper or find_subscription_helper(preset)
    if preset == "claude_subscription":
        code, output, _ = _run([str(helper), "auth", "status"], timeout=10)
        try:
            state = json.loads(output)
        except (ValueError, TypeError):
            return False
        return (
            code == 0
            and isinstance(state, dict)
            and state.get("loggedIn") is True
            and state.get("authMethod") == "claude.ai"
        )
    code, output, error = _run([*_codex_base(helper), "login", "status"], timeout=10)
    return code == 0 and (output + error).strip() == "Logged in using ChatGPT"


def connect_subscription(
    preset: str, *, cancel: threading.Event | None = None
) -> SubscriptionConnection:
    helper = find_subscription_helper(preset)
    if subscription_connected(preset, helper=helper):
        return SubscriptionConnection.EXISTING_LOGIN
    arguments = (
        [str(helper), "auth", "login", "--claudeai"]
        if preset == "claude_subscription"
        else [*_codex_base(helper), "login"]
    )
    code, _, _ = _run(arguments, timeout=300, cancel=cancel)
    if code != 0 or not subscription_connected(preset, helper=helper):
        raise SubscriptionError(
            "Subscription sign-in did not complete. Sign in with the selected subscription "
            "and retry. No API key or alternative provider was used."
        )
    return SubscriptionConnection.NEW_LOGIN


def generate_subscription_text(
    preset: str,
    model: str,
    system: str,
    source: str,
    *,
    web_research: bool = False,
    cancel: threading.Event | None = None,
) -> str:
    helper = find_subscription_helper(preset)
    if not subscription_connected(preset, helper=helper):
        raise SubscriptionError(
            "Connect the selected subscription in Description settings before generating. "
            "An API-key login cannot be used for this subscription request. Your text is kept."
        )
    if preset == "claude_subscription":
        arguments = [
            str(helper),
            "--safe-mode",
            "--print",
            "--output-format",
            "stream-json" if web_research else "json",
            "--model",
            model,
            "--tools",
            "WebSearch" if web_research else "",
            "--strict-mcp-config",
            "--mcp-config",
            '{"mcpServers":{}}',
            "--setting-sources",
            "",
            "--settings",
            '{"disableAllHooks":true}',
            "--no-session-persistence",
            "--disable-slash-commands",
            "--max-turns",
            "8" if web_research else "1",
            "--system-prompt",
            system,
        ]
        if web_research:
            arguments.extend(
                ["--verbose", "--allowedTools", "WebSearch", "--permission-mode", "dontAsk"]
            )
        run_options = {"cancel": cancel} if cancel is not None else {}
        code, output, error = _run(arguments, input_text=source, timeout=180, **run_options)
        if web_research:
            if code != 0:
                raise SubscriptionError(_research_failure(output, error))
            return _research_response(preset, output)
        if code != 0:
            raise SubscriptionError(_generation_failure(output, error))
        try:
            payload = json.loads(output)
            text = payload["result"]
            if payload.get("is_error") or not isinstance(text, str) or not text.strip():
                raise ValueError
        except (ValueError, KeyError, TypeError) as exc:
            raise SubscriptionError(
                "Claude did not return publishing text. Your review is kept."
            ) from exc
    else:
        arguments = [
            *_codex_base(helper),
            "exec",
            "--ignore-user-config",
            "--ignore-rules",
            "--ephemeral",
            "--skip-git-repo-check",
            "--sandbox",
            "read-only",
            "--disable",
            "shell_tool",
            "--disable",
            "multi_agent",
            "--disable",
            "apps",
            "--disable",
            "plugins",
            "--disable",
            "hooks",
            "--disable",
            "view_image",
            "--disable",
            "image_generation",
            "--disable",
            "skill_search",
            "--enable",
            "skip_host_skill_discovery",
            "--config",
            'web_search="live"' if web_research else 'web_search="disabled"',
            "--config",
            "project_doc_max_bytes=0",
            "--config",
            "analytics.enabled=false",
            "--config",
            "feedback.enabled=false",
            "--config",
            'history.persistence="none"',
            "--model",
            model,
            "--color",
            "never",
            "-",
        ]
        if web_research:
            arguments.insert(-1, "--json")
        run_options = {"cancel": cancel} if cancel is not None else {}
        code, text, error = _run(
            arguments, input_text=system + "\n\n" + source, timeout=180, **run_options
        )
        if web_research:
            if code != 0:
                raise SubscriptionError(_research_failure(text, error))
            return _research_response(preset, text)
        if code != 0:
            raise SubscriptionError(_generation_failure(text, error))
    if not text.strip():
        raise SubscriptionError(
            "Subscription generation failed. Your review is kept. "
            "GazeCut did not switch providers or use API billing."
        )
    return text.strip()


def _research_failure(output: str, error: str) -> str:
    reason = FAILURE_REASONS[failure_category(output, error)]
    return (
        f"Public-video research failed: {reason}. Your draft is kept. Retry, or explicitly "
        "turn research off."
    )


def _generation_failure(output: str, error: str) -> str:
    reason = FAILURE_REASONS[failure_category(output, error)]
    return (
        f"Subscription generation failed: {reason}. Your review is kept. "
        "GazeCut did not switch providers or use API billing."
    )


def _research_response(preset: str, output: str) -> str:
    """Require successful web-tool activity, never just a model's claim of research."""
    final, searched = "", False
    searches: set[str] = set()
    try:
        for line in output.splitlines():
            event = json.loads(line)
            if not isinstance(event, dict) or event.get("type") in ("error", "turn.failed"):
                raise ValueError
            if preset == "claude_subscription":
                content = event.get("message", {}).get("content", [])
                for block in content if isinstance(content, list) else []:
                    if block.get("type") == "tool_use":
                        if block.get("name") != "WebSearch":
                            raise ValueError
                        searches.add(block["id"])
                    if (
                        block.get("type") == "tool_result"
                        and block.get("tool_use_id") in searches
                        and not block.get("is_error")
                    ):
                        searched = True
                if event.get("type") == "result":
                    if event.get("is_error"):
                        raise ValueError
                    final = event.get("result", "")
            else:
                item = event.get("item", {})
                if item.get("type") in ("command_execution", "file_change", "mcp_tool_call"):
                    raise ValueError
                if event.get("type") == "item.completed":
                    if item.get("type") == "web_search":
                        if item.get("status") in ("failed", "cancelled"):
                            raise ValueError
                        searched = True
                    elif item.get("type") == "agent_message":
                        final = item.get("text", "")
        if not searched or not isinstance(final, str) or not final.strip():
            raise ValueError
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise SubscriptionError(
            "The selected subscription did not complete verifiable web research. "
            "Your draft is kept. Retry, or turn research off to draft without it."
        ) from exc
    return final.strip()
