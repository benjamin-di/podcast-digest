"""Tests for built-in Best passage timestamp validation in summarize()."""
from __future__ import annotations

import pytest

from podcast_digest.llm import UnusableReply
from podcast_digest.summarize import (
    SummarizationInput,
    stamp_checker,
    summarize,
)
from podcast_digest.transcribe import Segment


class FakeCompleter:
    """Simulated completer — no network or external backend."""

    label = "fake"

    def __init__(self, reply: str):
        self.reply = reply
        self.calls: list[dict] = []

    def config_problem(self):
        return None

    def complete(self, *, system, prompt, purpose, guid=None, validate=None):
        self.calls.append({"system": system, "prompt": prompt, "purpose": purpose})
        if validate is not None and validate(self.reply):
            raise UnusableReply(f"invalid result: {self.reply}")
        return self.reply


def _input(**over) -> SummarizationInput:
    kw = dict(
        podcast_name="Fictional Show",
        title="Episode 1",
        published_at="2026-01-01",
        duration_seconds=5400,  # 90 minutes
        description=None,
        transcript_text="",
        segments=[],
    )
    kw.update(over)
    return SummarizationInput(**kw)


def _timed_text(*stamps: str) -> str:
    return "\n".join(f"[{s}] Host: discussion at {s}." for s in stamps)


def _90m_segments(step_seconds: int = 30) -> list[Segment]:
    return [
        Segment(start=float(t), end=float(t) + 5.0, text=f"line at {t}")
        for t in range(0, 5401, step_seconds)
    ]


# ---- Reported symptom fail-first regression ---------------------------------


@pytest.mark.parametrize("style", ["general", "finance"])
def test_past_end_best_passage_is_omitted_on_90_minute_episode(style):
    reply = (
        "<h2>Worth listening in full?</h2>"
        "<p>6/10.</p>"
        "<p><strong>Best passage:</strong> [02:00:00]–[02:05:00] — Wrong</p>"
    )
    fake = FakeCompleter(reply)
    html = summarize(
        _input(duration_seconds=5400, segments=_90m_segments()),
        completer=fake,
        style=style,
    )
    assert html == "<h2>Worth listening in full?</h2><p>6/10.</p>"
    assert len(fake.calls) == 1


# ---- Exact stamps shown to the model ----------------------------------------


def test_endpoints_must_match_exact_stamps_shown_to_model():
    # Segments every 10s: _format_transcript only shows [00:00:00], [00:00:30], [00:01:00], ...
    # Intermediate segments (e.g. 00:00:10, 00:05:10) exist in inp.segments but are NOT shown.
    segs = _90m_segments(step_seconds=10)

    valid_reply = (
        "<h2>Worth listening in full?</h2>"
        "<p><strong>7/10.</strong> Crisp debate.</p>"
        "<p><strong>Best passage:</strong> [00:00:30]–[00:05:00] — Real exchange.</p>"
    )
    assert summarize(_input(segments=segs), completer=FakeCompleter(valid_reply)) == valid_reply

    # Start exists in segments (10s) but was not emitted as a stamp to the model.
    unshown_start = (
        "<h2>Worth listening in full?</h2>"
        "<p><strong>7/10.</strong> Crisp debate.</p>"
        "<p><strong>Best passage:</strong> [00:00:10]–[00:05:00] — Unshown start.</p>"
    )
    assert (
        summarize(_input(segments=segs), completer=FakeCompleter(unshown_start))
        == "<h2>Worth listening in full?</h2><p><strong>7/10.</strong> Crisp debate.</p>"
    )

    # End exists in segments (310s) but was not emitted as a stamp to the model.
    unshown_end = (
        "<h2>Worth listening in full?</h2>"
        "<p><strong>7/10.</strong> Crisp debate.</p>"
        "<p><strong>Best passage:</strong> [00:00:30]–[00:05:10] — Unshown end.</p>"
    )
    assert (
        summarize(_input(segments=segs), completer=FakeCompleter(unshown_end))
        == "<h2>Worth listening in full?</h2><p><strong>7/10.</strong> Crisp debate.</p>"
    )


def test_segments_take_precedence_over_transcript_text_for_shown_stamps():
    # When segments are present, _format_transcript ignores transcript_text.
    # [00:01:15] is only in transcript_text, never shown to the model.
    inp = _input(
        segments=_90m_segments(step_seconds=60),
        transcript_text=_timed_text("00:01:15", "00:06:15"),
    )
    reply = (
        "<h2>Worth listening in full?</h2>"
        "<p>6/10.</p>"
        "<p><strong>Best passage:</strong> [00:01:15]–[00:06:15] — From unused fallback.</p>"
    )
    assert (
        summarize(inp, completer=FakeCompleter(reply))
        == "<h2>Worth listening in full?</h2><p>6/10.</p>"
    )


def test_single_digit_hour_matches_shown_stamp():
    inp = _input(transcript_text=_timed_text("00:10:00", "00:15:00"))
    reply = (
        "<h2>Worth listening in full?</h2>"
        "<p>6/10.</p>"
        "<p><strong>Best passage:</strong> [0:10:00]–[0:15:00] — Valid clock.</p>"
    )
    assert summarize(inp, completer=FakeCompleter(reply)) == reply


# ---- Ordering, legal clocks, 2-20 min inclusive, known duration -------------


@pytest.mark.parametrize(
    "start,end,expected_valid",
    [
        ("00:10:00", "00:11:59", False),  # 119s: under 2 min
        ("00:10:00", "00:12:00", True),   # 120s: exact 2 min lower bound
        ("00:10:00", "00:30:00", True),   # 1200s: exact 20 min upper bound
        ("00:10:00", "00:30:01", False),  # 1201s: over 20 min
        ("00:15:00", "00:15:00", False),  # equal
        ("00:15:00", "00:10:00", False),  # reversed
        ("01:25:00", "01:30:00", True),   # exact end of 90m (5400s) episode
        ("01:25:00", "01:30:01", False),  # 1s past known 90m duration
    ],
)
def test_range_length_order_and_duration_boundaries(start, end, expected_valid):
    inp = _input(duration_seconds=5400, transcript_text=_timed_text(start, end))
    reply = (
        "<h2>Worth listening in full?</h2>"
        "<p>7/10.</p>"
        f"<p><strong>Best passage:</strong> [{start}]–[{end}] — Boundary case.</p>"
    )
    out = summarize(inp, completer=FakeCompleter(reply))
    if expected_valid:
        assert out == reply
    else:
        assert out == "<h2>Worth listening in full?</h2><p>7/10.</p>"


def test_unknown_duration_validates_against_shown_stamps_and_length():
    inp = _input(duration_seconds=None, transcript_text=_timed_text("01:25:00", "01:35:00"))
    valid = (
        "<h2>Worth listening in full?</h2>"
        "<p>7/10.</p>"
        "<p><strong>Best passage:</strong> [01:25:00]–[01:35:00] — Valid.</p>"
    )
    assert summarize(inp, completer=FakeCompleter(valid)) == valid

    unshown = (
        "<h2>Worth listening in full?</h2>"
        "<p>7/10.</p>"
        "<p><strong>Best passage:</strong> [02:00:00]–[02:05:00] — Unshown.</p>"
    )
    assert (
        summarize(inp, completer=FakeCompleter(unshown))
        == "<h2>Worth listening in full?</h2><p>7/10.</p>"
    )


@pytest.mark.parametrize(
    "bad_range",
    [
        "[00:60:00]–[00:65:00]",
        "[00:10:60]–[00:15:00]",
        "[00:10:99]–[00:15:00]",
        "[10:00]–[15:00]",
        "[00:10:00:00]–[00:15:00]",
        "-00:10:00–00:15:00",
        "[00:10:00] — only one timestamp",
        "[00:10:00–00:15:00",
        "around minute 10 to 15",
        "none",
    ],
)
def test_illegal_clocks_and_malformed_ranges_are_omitted(bad_range):
    # Even if a bogus clock string appears literally in transcript_text, it is not a legal clock.
    inp = _input(
        transcript_text=(
            "[00:10:00] a [00:15:00] b [00:60:00] c [00:65:00] d [00:10:60] e [00:10:99] f"
        )
    )
    reply = (
        "<h2>Worth listening in full?</h2>"
        "<p>5/10.</p>"
        f"<p><strong>Best passage:</strong> {bad_range} — Bad.</p>"
    )
    assert (
        summarize(inp, completer=FakeCompleter(reply))
        == "<h2>Worth listening in full?</h2><p>5/10.</p>"
    )


# ---- Sparse and untimed transcripts -----------------------------------------


@pytest.mark.parametrize(
    "transcript_text",
    [
        "Completely untimed transcript without any brackets or clocks.",
        "[00:00:00] Only a single opening marker.",
        "[00:00:00] Start.\n[00:30:00] Half hour later.",
    ],
)
def test_sparse_and_untimed_transcripts_omit_unsupported_best_passage(transcript_text):
    reply = (
        "<h2>Worth listening in full?</h2>"
        "<p><strong>6/10.</strong> Solid interview.</p>"
        "<p><strong>Best passage:</strong> [00:05:00]–[00:10:00] — Invented.</p>"
    )
    out = summarize(
        _input(duration_seconds=5400, transcript_text=transcript_text),
        completer=FakeCompleter(reply),
    )
    assert out == "<h2>Worth listening in full?</h2><p><strong>6/10.</strong> Solid interview.</p>"


def test_sparse_transcript_with_two_valid_markers_allows_exact_match():
    inp = _input(duration_seconds=5400, transcript_text=_timed_text("00:05:00", "00:10:00"))
    reply = (
        "<h2>Worth listening in full?</h2>"
        "<p><strong>6/10.</strong> Solid interview.</p>"
        "<p><strong>Best passage:</strong> [00:05:00]–[00:10:00] — Exact sparse match.</p>"
    )
    assert summarize(inp, completer=FakeCompleter(reply)) == reply


# ---- Alternate HTML emphasis, separators, unbracketed, unusual markup -------


@pytest.mark.parametrize(
    "best_passage_html",
    [
        "<p><strong>Best passage:</strong> 00:10:00–00:15:00 — Unbracketed en-dash.</p>",
        "<p><strong>Best passage:</strong> 00:10:00 - 00:15:00 — Hyphen with spaces.</p>",
        "<p><strong>Best passage:</strong> 00:10:00 to 00:15:00 — Word separator.</p>",
        "<p><strong>Best passage:</strong> 00:10:00 through 00:15:00 — Through.</p>",
        "<p><strong>Best passage:</strong> 00:10:00 -> 00:15:00 — ASCII arrow.</p>",
        "<p><strong>Best passage:</strong> [00:10:00]&ndash;[00:15:00] &mdash; Entities.</p>",
        "<p><strong>Best passage:</strong> [00:10:00–00:15:00] — Single bracket pair.</p>",
        "<p><strong>Best passage:</strong> (00:10:00–00:15:00) — Parentheses.</p>",
        "<p><em>Best passage</em>: <strong>[00:10:00]</strong>–<strong>[00:15:00]</strong> — Emphasis.</p>",
        "<p><b>Best passage:</b> <code>00:10:00</code> to <code>00:15:00</code> — Code tags.</p>",
        "<p>Best passage: [00:10:00]–[00:15:00] — Plain paragraph.</p>",
        "<p><strong>Best passage:</strong> [00:10:00]–[00:15:00] — Refers back to [00:02:00].</p>",
    ],
)
def test_valid_alternate_html_emphasis_and_separators_are_preserved(best_passage_html):
    inp = _input(transcript_text=_timed_text("00:02:00", "00:10:00", "00:15:00"))
    reply = f"<h2>Worth listening in full?</h2><p><strong>7/10.</strong> Worth it.</p>{best_passage_html}"
    assert summarize(inp, completer=FakeCompleter(reply)) == reply


@pytest.mark.parametrize(
    "section_body,expected_body",
    [
        (
            "<p><strong>6/10.</strong> Great debate.<br>"
            "<strong>Best passage:</strong> [02:00:00]–[02:05:00] — Wrong</p>",
            "<p><strong>6/10.</strong> Great debate.</p>",
        ),
        (
            "<p><strong>6/10.</strong> Great debate.<br/>"
            "<em>Best passage:</em> 02:00:00 to 02:05:00 — Wrong</p>",
            "<p><strong>6/10.</strong> Great debate.</p>",
        ),
        (
            "<p><strong>6/10.</strong> Great debate. "
            "<strong>Best passage:</strong> 02:00:00 - 02:05:00 — Wrong</p>",
            "<p><strong>6/10.</strong> Great debate.</p>",
        ),
        (
            "<p><strong>6/10.</strong> Great debate.</p>"
            "<p><em>Best passage</em>: 02:00:00 &ndash; 02:05:00 &mdash; Wrong</p>",
            "<p><strong>6/10.</strong> Great debate.</p>",
        ),
        (
            "<p><strong>6/10.</strong> Great debate.</p>"
            "<ul><li><strong>Best passage:</strong> [02:00:00]–[02:05:00] — Wrong</li></ul>",
            "<p><strong>6/10.</strong> Great debate.</p>",
        ),
        (
            "<ul><li><strong>6/10.</strong> Great debate.</li>"
            "<li><strong>Best passage:</strong> [02:00:00]–[02:05:00] — Wrong</li></ul>",
            "<ul><li><strong>6/10.</strong> Great debate.</li></ul>",
        ),
        (
            "<p><strong>6/10.</strong> Great debate.</p>"
            "<h3>Best passage</h3><p>[02:00:00]–[02:05:00] — Wrong</p>",
            "<p><strong>6/10.</strong> Great debate.</p>",
        ),
        (
            "<p><strong>6/10.</strong> Great debate.</p>"
            "<div><b>Best passage:</b> [02:00:00]–[02:05:00] — Wrong</div>",
            "<p><strong>6/10.</strong> Great debate.</p>",
        ),
        (
            "<p><strong>6/10.</strong> Great debate."
            "<p><strong>Best passage:</strong> [02:00:00]–[02:05:00] — Unclosed p",
            "<p><strong>6/10.</strong> Great debate.",
        ),
        (
            "<p><strong>6/10.</strong> Great debate."
            "<p><strong>Best passage:</strong> [02:00:00]–[02:05:00] — Closed second p</p>",
            "<p><strong>6/10.</strong> Great debate.",
        ),
        (
            "<div><p><strong>6/10.</strong> Great debate.</p>"
            "<p><strong>Best passage:</strong> [02:00:00]–[02:05:00] — Inside div</p></div>",
            "<div><p><strong>6/10.</strong> Great debate.</p></div>",
        ),
        (
            "<p><strong>6/10.</strong> Great debate.</p>\n"
            "<strong>Best passage:</strong> [02:00:00]–[02:05:00] — Bare trailing",
            "<p><strong>6/10.</strong> Great debate.</p>",
        ),
        (
            "<p><strong>6/10.</strong> Great debate.</p>"
            "<p><strong>Best passage:</strong> [02:00:00]–[02:05:00] — not [00:10:00]–[00:15:00]</p>",
            "<p><strong>6/10.</strong> Great debate.</p>",
        ),
    ],
)
def test_invalid_unusual_markup_is_omitted_preserving_score(section_body, expected_body):
    inp = _input(transcript_text=_timed_text("00:10:00", "00:15:00"))
    reply = f"<h2>Worth listening in full?</h2>{section_body}"
    assert summarize(inp, completer=FakeCompleter(reply)) == (
        f"<h2>Worth listening in full?</h2>{expected_body}"
    )


# ---- Preserving other sections, prose, custom prompts, stamp_checker --------


def test_other_sections_and_prose_mentions_of_best_passage_are_preserved():
    inp = _input(transcript_text=_timed_text("00:05:00", "00:10:00", "00:15:00"))
    reply = (
        "<h2>TL;DR</h2><p>Summary of the episode.</p>"
        "<h2>Key takeaways</h2><ul><li>The author said the best passage was chapter three.</li></ul>"
        "<h2>Timestamped highlights</h2><ul><li><strong>[00:05:00]</strong> — Opening</li></ul>"
        "<h2>Worth listening in full?</h2>"
        "<p><strong>6/10.</strong> The best passage is the ending.</p>"
        "<p><strong>Best passage:</strong> [02:00:00]–[02:05:00] — Wrong</p>"
        "<h2>Jargon</h2><ul><li><strong>TERM</strong> — Def.</li></ul>"
    )
    expected = (
        "<h2>TL;DR</h2><p>Summary of the episode.</p>"
        "<h2>Key takeaways</h2><ul><li>The author said the best passage was chapter three.</li></ul>"
        "<h2>Timestamped highlights</h2><ul><li><strong>[00:05:00]</strong> — Opening</li></ul>"
        "<h2>Worth listening in full?</h2>"
        "<p><strong>6/10.</strong> The best passage is the ending.</p>"
        "<h2>Jargon</h2><ul><li><strong>TERM</strong> — Def.</li></ul>"
    )
    assert summarize(inp, completer=FakeCompleter(reply)) == expected


def test_custom_prompt_is_not_modified_by_best_passage_validation(tmp_path):
    custom = tmp_path / "custom.txt"
    custom.write_text("Custom prompt.\n")
    reply = (
        "<h2>Worth listening in full?</h2>"
        "<p>6/10.</p>"
        "<p><strong>Best passage:</strong> [02:00:00]–[02:05:00] — Custom output</p>"
    )
    out = summarize(
        _input(duration_seconds=5400, segments=_90m_segments()),
        completer=FakeCompleter(reply),
        prompt_file=str(custom),
    )
    assert out == reply


def test_stamp_checker_unchanged_for_insights():
    # Sparse transcript (<5 markers) still uses duration-only check in stamp_checker.
    inp = _input(duration_seconds=5400, transcript_text="[00:00:00] only one")
    backed = stamp_checker(inp)
    assert backed(300) is True
    assert backed(7200) is False


@pytest.mark.parametrize("heading", [
    "<h2>Listening recommendation</h2>",
    "<h2><strong>Worth listening in full?</strong></h2>",
])
def test_passage_checks_do_not_depend_on_exact_section_heading(heading):
    score = "<p>7/10. A memorable debate.</p>"
    reply = heading + score + "<p><strong>Best passage:</strong> [02:00:00]–[02:05:00]</p>"
    assert summarize(_input(), completer=FakeCompleter(reply)) == heading + score


@pytest.mark.parametrize("content", [
    "<ul><li>The guest reads their <em>best passage</em> from the book about railways.</li></ul>",
    "<ul><li>Best passage in the interview comes when the guest explains bond yields.</li></ul>",
    "<p>The editor chose the best passage: an interview with the guard.</p>",
    "<h3>Best passage</h3><p>Our book club discussed chapter four.</p>",
    "<p><strong>7/10.</strong> The <em>best passage</em> is the walk.<br>"
    "<strong>Best passage:</strong> [00:10:00]–[00:15:00] — Great walk.</p>",
])
def test_ordinary_prose_does_not_start_a_recommendation(content):
    reply = "<h2>Key takeaways</h2>" + content
    inp = _input(transcript_text=_timed_text("00:10:00", "00:15:00"))
    assert summarize(inp, completer=FakeCompleter(reply)) == reply


@pytest.mark.parametrize("fragment", [
    "<p><strong>Best pass&#97;ge:</strong> {times}</p>",
    '<h3>Best passage</h3><p class="bp">{times}</p>',
    "<h4>Best passage</h4><p>{times}</p>",
    "<h3>Best passage</h3><ul><li>{times}</li></ul>",
    "<p>Best passage: {times}</p>",
    "<p>Best passage {times}</p>",
    "<p>Best passage:<br>{times}</p>",
])
def test_heading_or_label_keeps_only_supported_ranges(fragment):
    heading = "<h2>Worth listening in full?</h2><p>6/10.</p>"
    inp = _input(transcript_text=_timed_text("00:10:00", "00:15:00"))
    valid = heading + fragment.format(times="[00:10:00]–[00:15:00] — Great walk")
    assert summarize(inp, completer=FakeCompleter(valid)) == valid
    invalid = heading + fragment.format(times="[02:00:00]–[02:05:00] — Wrong")
    assert summarize(inp, completer=FakeCompleter(invalid)) == heading


@pytest.mark.parametrize("label", [
    "<br>Best passage — ",
    "<strong>Best passage:</strong> ",
    '<br><a href="https://example.com">Best passage:</a> ',
    "<br><strong>Best pass&#97;ge:</strong> ",
])
def test_inline_range_after_emphasized_prose_keeps_entire_score(label):
    score = "<h2>Worth listening in full?</h2><p>7/10. The <em>best passage</em> is the walk."
    reply = score + label + "[02:00:00]–[02:05:00] — Wrong</p>"
    assert summarize(_input(), completer=FakeCompleter(reply)) == score + "</p>"


def test_inline_label_after_score_keeps_closing_tag():
    score = "<h2>Worth listening in full?</h2><p><strong>7/10.</strong>"
    reply = score + " <strong>Best passage:</strong> [02:00:00]–[02:05:00] — Wrong</p>"
    assert summarize(_input(), completer=FakeCompleter(reply)) == score + "</p>"


@pytest.mark.parametrize("label", [
    "<strong>Best passage:</strong><br>\n",
    "<strong>Best passage:</strong><br> ",
    "<strong>Best passage:</strong> <br>",
    "<strong>Best passage</strong><br>\n",
    "<strong>Best passage</strong> <br>",
    "<strong>Best passage</strong><br>— ",
    "<strong>Best passage</strong> - ",
    "Best\npassage:&nbsp;",
])
def test_multiline_labels_preserve_supported_times_only(label):
    inp = _input(transcript_text=_timed_text("00:10:00", "00:15:00"))
    heading = "<h2>Worth listening in full?</h2>"
    for prefix in ("", "7/10. Solid.<br>"):
        start = heading + "<p>" + prefix + label
        good = start + "[00:10:00]–[00:15:00] — Good.</p>"
        bad = start + "[02:00:00]–[02:05:00] — Wrong.</p>"
        assert summarize(inp, completer=FakeCompleter(good)) == good
        expected = heading + ("<p>7/10. Solid.</p>" if prefix else "")
        assert summarize(inp, completer=FakeCompleter(bad)) == expected


@pytest.mark.parametrize("score,separator", [
    ('7/10. Worth hearing for the "walk."', " "),
    ("7/10. Worth hearing for the “walk.”", " "),
    ("7/10. Worth hearing for the &ldquo;walk.&rdquo;", " "),
    ("7/10. Worth hearing (especially the walk.)", " "),
    ("<strong>7/10</strong>", " — "),
    ("<strong>7/10</strong>", "; "),
    ("<strong>7/10</strong>", "\n"),
    ("<strong>7/10</strong>", "&nbsp;"),
    ("<strong>7/10</strong>", " | "),
    ("<strong>7/10</strong>", "<br>\n "),
    ("<strong>7/10</strong>", " &mdash; "),
    ("<strong>7/10</strong>", " - "),
    ("<strong>7/10.</strong>", "<br>&nbsp;"),
    ("<strong>7/10 —</strong>", " "),
    ("<strong>7/10;</strong>", " "),
    ("<strong>7/10. </strong>", ""),
    ("<strong><em>7/10 </em></strong>", " "),
])
@pytest.mark.parametrize("invalid", [
    "[02:00:00]–[02:05:00] — Wrong.",
    "around minute 10 to 15.",
    "none.",
    "~[02:00:00]–[02:05:00]",
])
def test_remove_inline_recommendation_without_changing_score(score, separator, invalid):
    start = "<h2>Worth listening in full?</h2><p>" + score
    reply = start + separator + f"<strong>Best passage:</strong> {invalid}</p>"
    assert summarize(_input(), completer=FakeCompleter(reply)) == start + "</p>"


@pytest.mark.parametrize("prose", [
    "The best passage from 10:00 to 15:00 is hilarious.",
    "The best passage from 10:00 is the walk.",
    "Worth hearing for the best passage (02:00:00–02:05:00) alone.",
    "The guest quotes the best passage 3:16 from the book.",
    "Best passage-level editing makes the show tighter.",
    "They picked the <em>best passage</em>: an interview.",
])
def test_prose_cannot_shadow_an_actual_recommendation(prose):
    inp = _input(transcript_text=_timed_text("00:10:00", "00:15:00"))
    item = f"<h2>Key takeaways</h2><ul><li>{prose}</li></ul>"
    start = f"<h2>Worth listening in full?</h2><p><strong>7/10.</strong> {prose}"
    for original in (item, start + "</p>", start + " <strong>Best passage:</strong> [00:10:00]–[00:15:00]</p>"):
        assert summarize(inp, completer=FakeCompleter(original)) == original
    bad = start + " <strong>Best passage:</strong> [02:00:00]–[02:05:00]</p>"
    assert summarize(inp, completer=FakeCompleter(bad)) == start + "</p>"


@pytest.mark.parametrize("prose", [
    "The second-best passage: an interview.",
    "The next-best passage — a spirited exchange.",
])
def test_hyphenated_prose_is_not_a_label(prose):
    reply = f"<h2>Key takeaways</h2><p>{prose}</p>"
    assert summarize(_input(), completer=FakeCompleter(reply)) == reply


@pytest.mark.parametrize("score,expected", [
    ("<strong>(7/10)</strong>", "<strong>(7/10)</strong>"),
    ("<strong>7/10:</strong>", "<strong>7/10:</strong>"),
    ("<strong>7/10.", "<strong>7/10.</strong>"),
    ("<em><strong>7/10.</strong> Good.", "<em><strong>7/10.</strong> Good.</em>"),
])
def test_wrapped_scores_remain_balanced(score, expected):
    heading = "<h2>Worth listening in full?</h2><p>"
    closing = "</em>" if score.startswith("<em>") else ("</strong>" if score.endswith(".") else "")
    reply = heading + score + " Best passage:" + closing + " [02:00:00]–[02:05:00]</p>"
    assert summarize(_input(), completer=FakeCompleter(reply)) == heading + expected + "</p>"
