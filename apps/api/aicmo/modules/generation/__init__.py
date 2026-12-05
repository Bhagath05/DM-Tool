"""Generic asynchronous generation jobs.

A reusable, kind-discriminated job record (`generation_jobs`) that moves
expensive LLM generation OFF the API request path and onto the existing ARQ
worker. Postgres is the source of truth for status + results; Redis/ARQ is the
transport. Piloted for content generation; extensible to ads/visuals/campaigns/
strategy via the executor registry (see `service.register_executor`).
"""
