"""What a console line looks like: login, password and shell prompts, and the last line of a transcript."""

import re

from ..shared.errors import CaptureFailure

PROMPT = re.compile(r"[A-Za-z0-9_./:-]{1,192}[#>]")

# A fragmented post-authentication banner can end exactly at "Last login:".
# It is history output, not a fresh request for a username.
LOGIN_PROMPT = re.compile(
    r"(?!last\s+login\s*:)(?:[A-Za-z0-9_.:-]{1,64}\s+)?(?:username|login(?:\s+as)?|user name):", re.I
)
PASSWORD_PROMPT = re.compile(r"password\s*:", re.I)
ANSI_CSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
# A device log message on the console: ``%FACILITY-SEVERITY-MNEMONIC:`` (Cisco IOS, IOS XE, NX-OS, ASA, Arista EOS),
# or with a multi-part facility and a space before the colon (IOS XR: ``%PKT_INFRA-LINK-3-UPDOWN :``).
# The guest prints it whenever an event happens, also right after a prompt; a prompt never contains ``%``.
LOG_MESSAGE = re.compile(r"%[A-Z][A-Z0-9_]*(?:-[A-Z][A-Z0-9_]*)*-[0-7]-[A-Z0-9_]+ ?:")


def without_trailing_log_messages(lines):
    """The lines without the complete log messages that follow the last other line (at least one line is kept)."""
    end = len(lines)
    while end > 1 and (not lines[end - 1].strip() or LOG_MESSAGE.search(lines[end - 1])):
        end -= 1
    return lines[:end]


def last_line(text, *, skip_log_messages=False):
    """The last line of a transcript, without terminal decoration.

    With ``skip_log_messages`` it is the line an interactive session waits at: a prompt followed only by log
    messages the guest printed after it. Waiting for a guest to boot keeps them, as a sign it is still busy.
    """
    lines = text.replace("\r\n", "\n").replace("\r", "\n").rstrip().split("\n")
    tail = (without_trailing_log_messages(lines) if skip_log_messages else lines)[-1]
    # Strip terminal decoration only from prompt framing, never configuration.
    return ANSI_CSI.sub("", tail).strip()


def session_tail(text):
    """The line a console session waits at: ``last_line`` skipping the log messages printed after a prompt."""
    return last_line(text, skip_log_messages=True)


def prompt_tail(text, *, operational=None):
    tail = session_tail(text)
    if re.fullmatch(r"[\w./:@*+-]{1,192}\([^()\r\n]*\)[#>]", tail) and not (
        operational and operational.fullmatch(tail)
    ):
        raise CaptureFailure("console_unsafe_mode")
    if re.search(
        r"initial configuration dialog|change.*password|old password|current password|new password|confirm password",
        text,
        re.I,
    ):
        raise CaptureFailure("console_not_ready")
    return tail
