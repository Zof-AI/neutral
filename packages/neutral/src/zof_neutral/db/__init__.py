"""Database package — SQLAlchemy models and Alembic migrations."""

# Registers the beta_factory_* tables on ZofNeutralBase.metadata, so schema builds
# from metadata (the CockroachDB bootstrap, the create_all fallback) include them.
from zof_neutral.db import beta_factory_models as _beta_factory_models  # noqa: F401
from zof_neutral.db.db_models import (
    DEFAULT_WORKSPACE_ID,
    ConversationBase,
    SqlAgent,
    SqlConversation,
    SqlConversationItem,
    SqlFile,
    SqlSessionPermission,
    SqlUser,
    ZofNeutralBase,
    current_workspace_id,
    workspace_scope,
)
from zof_neutral.db.query_context import current_query_name, query_name_scope

__all__ = [
    "DEFAULT_WORKSPACE_ID",
    "ConversationBase",
    "SqlAgent",
    "SqlConversation",
    "SqlConversationItem",
    "SqlFile",
    "SqlSessionPermission",
    "SqlUser",
    "ZofNeutralBase",
    "current_query_name",
    "current_workspace_id",
    "query_name_scope",
    "workspace_scope",
]
