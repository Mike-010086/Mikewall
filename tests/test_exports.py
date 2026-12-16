"""Public export surface: top-level and core re-exports stay wired.

Guards against a module landing with a public interface that the
package ``__init__`` never re-exports, and against ``__all__``
listing names that were never imported (which breaks
``from mikewall.core import <name>`` and star imports).
"""

import mikewall
import mikewall.core
from mikewall import (
    ApprovalDecision,
    ApprovalDenied,
    ApprovalGate,
    ApprovalRequest,
    GatedToolRegistry,
    PermissionTier,
    StagedWorkspace,
    StagingError,
    discard,
    promote,
    stage_workspace,
)
from mikewall.approval import (
    ApprovalDecision as ApprovalDecisionImpl,
)
from mikewall.approval import (
    ApprovalDenied as ApprovalDeniedImpl,
)
from mikewall.approval import (
    ApprovalGate as ApprovalGateImpl,
)
from mikewall.approval import (
    ApprovalRequest as ApprovalRequestImpl,
)
from mikewall.approval import (
    GatedToolRegistry as GatedToolRegistryImpl,
)
from mikewall.approval import (
    PermissionTier as PermissionTierImpl,
)
from mikewall.core import staging
from mikewall.core.staging import (
    StagedWorkspace as StagedWorkspaceImpl,
)
from mikewall.core.staging import (
    StagingError as StagingErrorImpl,
)
from mikewall.core.staging import (
    discard as discard_impl,
)
from mikewall.core.staging import (
    promote as promote_impl,
)
from mikewall.core.staging import (
    stage_workspace as stage_workspace_impl,
)

TOP_LEVEL_APPROVAL = {
    "PermissionTier": (PermissionTier, PermissionTierImpl),
    "ApprovalGate": (ApprovalGate, ApprovalGateImpl),
    "ApprovalRequest": (ApprovalRequest, ApprovalRequestImpl),
    "ApprovalDecision": (ApprovalDecision, ApprovalDecisionImpl),
    "ApprovalDenied": (ApprovalDenied, ApprovalDeniedImpl),
    "GatedToolRegistry": (GatedToolRegistry, GatedToolRegistryImpl),
}

TOP_LEVEL_STAGING = {
    "stage_workspace": (stage_workspace, stage_workspace_impl),
    "StagedWorkspace": (StagedWorkspace, StagedWorkspaceImpl),
    "promote": (promote, promote_impl),
    "discard": (discard, discard_impl),
    "StagingError": (StagingError, StagingErrorImpl),
}


def test_top_level_approval_exports_are_the_real_objects() -> None:
    for name, (exported, impl) in TOP_LEVEL_APPROVAL.items():
        assert exported is impl, name
        assert name in mikewall.__all__


def test_top_level_staging_exports_are_the_real_objects() -> None:
    for name, (exported, impl) in TOP_LEVEL_STAGING.items():
        assert exported is impl, name
        assert name in mikewall.__all__


def test_core_reexports_full_staging_interface() -> None:
    for name in staging.__all__:
        assert getattr(mikewall.core, name) is getattr(staging, name), name
        assert name in mikewall.core.__all__


def test_all_entries_exist_and_are_unique() -> None:
    for package in (mikewall, mikewall.core):
        assert len(package.__all__) == len(set(package.__all__)), package.__name__
        for name in package.__all__:
            assert hasattr(package, name), f"{package.__name__}.__all__ lists missing {name}"
