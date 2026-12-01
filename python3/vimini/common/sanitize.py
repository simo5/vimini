# Vimini Agent Package
# Sanitization helpers for text coming from the model and rendered in the UI.
import unicodedata

# A commit subject is rendered as a single buffer line, so it must stay short
# and must never carry embedded newlines or control characters.
MAX_COMMIT_SUBJECT_LENGTH = 72
# Generic cap for other model-provided values interpolated into UI lines.
MAX_DISPLAY_LINE_LENGTH = 200


def _strip_control_chars(text):
    """Removes Unicode control and format characters from text."""
    return "".join(ch for ch in text if unicodedata.category(ch)[0] != "C")


def sanitize_single_line(text, max_length=None):
    """
    Flattens arbitrary text into a single, display-safe line.

    Model-provided values are interpolated into chat buffer lines and popup
    contents, so any embedded newline would let them forge extra UI lines (for
    example a fake '< user prompt' or a bogus 'Waiting for prompt' marker).
    Runs of whitespace (including newlines, carriage returns and tabs) are
    therefore collapsed into a single space and control/format characters are
    removed. When max_length is set the result is truncated (and stripped).
    """
    if text is None:
        return ""
    normalized = unicodedata.normalize("NFC", str(text))
    cleaned = _strip_control_chars(" ".join(normalized.split())).strip()
    if max_length is not None and len(cleaned) > max_length:
        return cleaned[:max_length].rstrip()
    return cleaned


def has_unsafe_single_line_chars(text):
    """Returns True if text contains newlines or non-space control characters."""
    if text is None:
        return False
    for ch in str(text):
        if ch in "\r\n":
            return True
        if unicodedata.category(ch)[0] == "C" and not ch.isspace():
            return True
    return False


def sanitize_commit_subject(subject, max_length=MAX_COMMIT_SUBJECT_LENGTH):
    """
    Validates and normalizes a commit subject before it is displayed.

    Returns (subject, error). The returned subject is always safe to render on
    a single line: embedded newlines/control characters are flattened and the
    value is capped to max_length. error is None when the caller may proceed,
    otherwise it is an actionable message explaining why the value must be
    rejected (empty subject, or an injection attempt via newlines/controls).
    """
    raw = "" if subject is None else unicodedata.normalize("NFC", str(subject))
    clean = sanitize_single_line(raw, max_length=max_length)

    if not clean:
        return "", "Commit rejected: 'subject' must be a non-empty single-line string."

    if has_unsafe_single_line_chars(raw):
        return clean, (
            "Commit rejected: 'subject' must be a single line without newlines "
            "or control characters."
        )

    # Overlong subjects are capped rather than rejected: the user reviews (and
    # can edit) the subject in the interactive commit buffer anyway.
    return clean, None
