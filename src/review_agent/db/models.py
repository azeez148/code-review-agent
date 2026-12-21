"""Registry that imports every ORM model module, so ``Base.metadata`` is complete.

Responsibility:
    One import that loads all tables: used by Alembic (``migrations/env.py``) for
    autogenerate and ``alembic check``, and by tests that need the full schema.

Owns:
    The list of model modules.

Does not own:
    Any model definition.

Boundaries:
    When a phase adds a model module, add its import here; otherwise Alembic cannot
    see the table and ``alembic check`` will report a mismatch with the migrations.
"""

from review_agent.audit import models as audit_models
from review_agent.github import models as github_models
from review_agent.review import models as review_models
from review_agent.runs import models as run_models
from review_agent.webhooks import models as webhook_models

__all__ = ["audit_models", "github_models", "review_models", "run_models", "webhook_models"]
