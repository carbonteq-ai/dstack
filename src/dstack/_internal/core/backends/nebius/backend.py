from dstack._internal.core.backends.base.backend import Backend
from dstack._internal.core.backends.nebius.compute import NebiusCompute
from dstack._internal.core.backends.nebius.models import (
    NebiusConfig,
    resolve_provisioning_precondition,
)
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.provisioning_preconditions import (
    ResolvedHTTPImageReadinessConfig,
)


class NebiusBackend(Backend):
    TYPE = BackendType.NEBIUS
    COMPUTE_CLASS = NebiusCompute

    def __init__(self, config: NebiusConfig):
        self.config = config
        self._compute = NebiusCompute(self.config)

    def compute(self) -> NebiusCompute:
        return self._compute

    def get_image_readiness_precondition(self) -> ResolvedHTTPImageReadinessConfig | None:
        return resolve_provisioning_precondition(self.config)
