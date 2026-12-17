"""P0-6A — weekly-brief email rendering (pure)."""

from __future__ import annotations

from types import SimpleNamespace

from aicmo.modules.notifications.render import _confidence_band, render_weekly_brief


def _action(title="Publish a lead page", why="You have no lead page yet.",
            expected="Likely 5-10 leads this week", conf=70, est="3 hours"):
    return SimpleNamespace(
        action_title=title, why=why, expected_result=expected, confidence=conf, estimated_time=est
    )


def _plan(actions=None, skip=None, headline="Grow your leads", focus="Focus on lead capture"):
    return SimpleNamespace(
        headline=headline, week_focus=focus, actions=actions or [], skip_this_week=skip or []
    )


def test_renders_core_content():
    subject, html = render_weekly_brief(
        _plan(actions=[_action()]), business_name="Acme Coffee",
        manage_url="http://localhost:3000/settings/notifications",
    )
    assert "Acme Coffee" in subject
    assert "Grow your leads" in html and "Focus on lead capture" in html
    assert "Publish a lead page" in html and "Likely 5-10 leads this week" in html
    assert "70%" in html and "Medium confidence" in html
    assert "/settings/notifications" in html
    # The non-execution promise is explicit.
    assert "never publishes or spends" in html


def test_escapes_dynamic_content():
    _, html = render_weekly_brief(
        _plan(actions=[_action(title="<script>alert(1)</script>", why="<img src=x>")]),
        business_name="<b>Evil</b> Co", manage_url="http://x",
    )
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;" in html
    assert "<b>Evil</b>" not in html  # business name escaped too
    assert "<img src=x>" not in html


def test_empty_actions_message():
    _, html = render_weekly_brief(_plan(actions=[]), business_name="Acme", manage_url="http://x")
    assert "No specific actions this week" in html


def test_caps_actions_at_three():
    acts = [_action(title=f"Action {i}") for i in range(6)]
    _, html = render_weekly_brief(_plan(actions=acts), business_name="Acme", manage_url="http://x")
    assert "Action 0" in html and "Action 2" in html
    assert "Action 3" not in html  # capped to 3


def test_confidence_bands():
    assert _confidence_band(85) == "High confidence"
    assert _confidence_band(70) == "Medium confidence"
    assert _confidence_band(45) == "Worth trying"
    assert _confidence_band(20) == "Exploratory"
