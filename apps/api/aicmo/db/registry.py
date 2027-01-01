"""Authoritative ORM model registry (P0-4B Stage 1).

Importing this module registers EVERY intended ORM model on ``Base.metadata``
exactly once. It is the single source of truth for model registration and is
imported by:

  * ``alembic/env.py``        — so autogenerate/``alembic check`` sees every model.
  * ``aicmo/main.py``         — so the runtime ORM metadata is complete.
  * test initialisation       — so tests compare against the full metadata.

Having one list (instead of divergent import sets in env.py vs main.py) is what
fixes the P0-4 registration defect: previously five modules were registered at
runtime (via router/model imports in main.py) but NOT in alembic/env.py, so
autogenerate proposed dropping their tables.

Rules:
  * Imports only — no side effects beyond model-class registration. Importing a
    ``*.models`` module must not start the app, open connections, or read config.
  * Keep this list in sync with the model modules on disk; the completeness test
    ``tests/db/test_model_registration_complete.py`` fails if a model module is
    omitted here.
"""

from __future__ import annotations

# --- auth / security ---
import aicmo.auth.models  # noqa: F401
import aicmo.security.models  # noqa: F401

# --- core tenancy / identity ---
import aicmo.modules.brands.models  # noqa: F401
import aicmo.modules.onboarding.models  # noqa: F401
import aicmo.modules.orgs.models  # noqa: F401
import aicmo.modules.rbac.models  # noqa: F401
import aicmo.modules.team.models  # noqa: F401
import aicmo.modules.users.models  # noqa: F401

# --- generation + creative ---
import aicmo.modules.ads.models  # noqa: F401
import aicmo.modules.campaigns.models  # noqa: F401
import aicmo.modules.content.models  # noqa: F401
import aicmo.modules.content.ops_models  # noqa: F401
import aicmo.modules.creative.design.models  # noqa: F401
import aicmo.modules.creative.gateway.models  # noqa: F401 (was missing from env.py)
import aicmo.modules.creative.models  # noqa: F401
import aicmo.modules.generation.models  # noqa: F401
import aicmo.modules.strategist.models  # noqa: F401
import aicmo.modules.video.models  # noqa: F401
import aicmo.modules.visuals.models  # noqa: F401
import aicmo.modules.visuals.render_models  # noqa: F401

# --- intelligence / agent / belief ---
import aicmo.modules.advisor.connectors_models  # noqa: F401 (was missing from env.py)
import aicmo.modules.advisor.creative_recommendation_models  # noqa: F401 (P0-5C.1)
import aicmo.modules.advisor.models  # noqa: F401
import aicmo.modules.agent.models  # noqa: F401 (was missing from env.py)
import aicmo.modules.agent_actions.models  # noqa: F401 (was missing from env.py)
import aicmo.modules.belief.models  # noqa: F401 (was missing from env.py)
import aicmo.modules.business_brain.models  # noqa: F401
import aicmo.modules.growth.models  # noqa: F401
import aicmo.modules.learning.models  # noqa: F401

# --- CRM / leads / discovery ---
import aicmo.modules.crm.assistant_models  # noqa: F401
import aicmo.modules.crm.email_models  # noqa: F401
import aicmo.modules.crm.models  # noqa: F401
import aicmo.modules.discovery.models  # noqa: F401
import aicmo.modules.leads.models  # noqa: F401

# --- distribution / publishing / social ---
import aicmo.modules.landing_pages.models  # noqa: F401
import aicmo.modules.publishing.models  # noqa: F401
import aicmo.modules.social.models  # noqa: F401

# --- ops / performance / notifications / integrations / autonomy ---
import aicmo.modules.autonomy.models  # noqa: F401
import aicmo.modules.integrations.models  # noqa: F401
import aicmo.modules.notifications.models  # noqa: F401
import aicmo.modules.operations.models  # noqa: F401
import aicmo.modules.performance.models  # noqa: F401

# --- billing ---
import aicmo.modules.billing.models  # noqa: F401
import aicmo.modules.billing.plan_models  # noqa: F401

# --- audit / telemetry ---
import aicmo.modules.ai_audit.models  # noqa: F401
import aicmo.modules.audit.models  # noqa: F401
import aicmo.modules.bundles.models  # noqa: F401
import aicmo.modules.trends.models  # noqa: F401
