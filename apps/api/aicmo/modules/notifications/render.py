"""P0-6A — proactive weekly-brief email rendering (pure, no I/O).

Renders a grounded ``WeeklyPlan`` into a plain, self-contained HTML email.
Every piece of dynamic content is HTML-escaped (the plan is partly LLM-authored
and the business name is user-supplied). No external resources, no tracking
pixels, no secrets — just the AI Coach's advice the user already sees in-app,
delivered to their own inbox.
"""

from __future__ import annotations

from html import escape

from aicmo.modules.coach.schemas import WeeklyPlan

# Keep the email digestible — the full plan always lives in-app.
_MAX_ACTIONS = 3


def _confidence_band(pct: int) -> str:
    if pct >= 80:
        return "High confidence"
    if pct >= 60:
        return "Medium confidence"
    if pct >= 40:
        return "Worth trying"
    return "Exploratory"


def render_weekly_brief(plan: WeeklyPlan, *, business_name: str, manage_url: str) -> tuple[str, str]:
    """Return ``(subject, html)`` for the weekly brief. Pure function."""
    biz = escape(business_name.strip() or "your business")
    subject = f"Your weekly growth brief — {business_name.strip() or 'DM Tool'}"[:200]

    actions_html = []
    for a in plan.actions[:_MAX_ACTIONS]:
        conf = max(0, min(100, int(a.confidence)))
        actions_html.append(
            "<div style=\"margin:0 0 16px;padding:14px 16px;border:1px solid #e5e7eb;border-radius:10px\">"
            f"<div style=\"font-weight:600;font-size:15px;color:#111827\">{escape(a.action_title)}</div>"
            f"<div style=\"margin-top:6px;color:#374151;font-size:14px\">{escape(a.why)}</div>"
            "<div style=\"margin-top:8px;font-size:13px;color:#6b7280\">"
            f"<strong>What to expect:</strong> {escape(a.expected_result)}</div>"
            "<div style=\"margin-top:4px;font-size:13px;color:#6b7280\">"
            f"<strong>{escape(_confidence_band(conf))}</strong> ({conf}%) · {escape(a.estimated_time)}</div>"
            "</div>"
        )
    if not actions_html:
        actions_html.append(
            "<p style=\"color:#6b7280;font-size:14px\">No specific actions this week — "
            "keep your current plan running.</p>"
        )

    skip_html = ""
    if plan.skip_this_week:
        items = "".join(f"<li>{escape(s)}</li>" for s in plan.skip_this_week[:4])
        skip_html = (
            "<p style=\"margin:20px 0 6px;font-weight:600;color:#111827;font-size:14px\">"
            "Safe to skip this week</p>"
            f"<ul style=\"margin:0;padding-left:18px;color:#6b7280;font-size:13px\">{items}</ul>"
        )

    html = (
        "<!DOCTYPE html><html><body style=\"margin:0;background:#f9fafb;"
        "font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif\">"
        "<div style=\"max-width:600px;margin:0 auto;padding:24px 16px\">"
        "<div style=\"font-size:12px;letter-spacing:.08em;text-transform:uppercase;color:#6b7280\">"
        "Your weekly growth brief</div>"
        f"<h1 style=\"margin:6px 0 2px;font-size:22px;color:#111827\">{escape(plan.headline)}</h1>"
        f"<div style=\"color:#6b7280;font-size:14px;margin-bottom:4px\">{biz}</div>"
        f"<p style=\"margin:14px 0 18px;color:#374151;font-size:15px\">{escape(plan.week_focus)}</p>"
        "<p style=\"margin:0 0 10px;font-weight:600;color:#111827;font-size:14px\">This week's moves</p>"
        f"{''.join(actions_html)}"
        f"{skip_html}"
        "<hr style=\"border:none;border-top:1px solid #e5e7eb;margin:24px 0 12px\">"
        "<p style=\"color:#9ca3af;font-size:12px;line-height:1.5\">"
        "You're receiving this because your weekly brief is on. "
        f"<a href=\"{escape(manage_url)}\" style=\"color:#6b7280\">Manage or pause in Settings → Notifications</a>."
        "<br>This is advice only — DM Tool never publishes or spends on your behalf.</p>"
        "</div></body></html>"
    )
    return subject, html
