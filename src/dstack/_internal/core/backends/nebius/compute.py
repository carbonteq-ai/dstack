import json
import math
import random
import shlex
import time
from collections.abc import Iterable
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from functools import cached_property
from typing import List, Optional
from uuid import uuid4

from gpuhunt import CPUArchitecture
from nebius.aio.operation import Operation as SDKOperation
from nebius.aio.service_error import RequestError, StatusCode
from nebius.api.nebius.billing.v1 import PricingPolicy, PricingPolicyStatus
from nebius.api.nebius.common.v1 import Operation
from nebius.sdk import SDK

from dstack._internal.core.backends.base.backend import Compute
from dstack._internal.core.backends.base.compute import (
    ComputeWithAllOffersCached,
    ComputeWithCreateInstanceSupport,
    ComputeWithInstanceVolumesSupport,
    ComputeWithMultinodeSupport,
    ComputeWithPlacementGroupSupport,
    ComputeWithPrivilegedSupport,
    generate_unique_instance_name,
    get_user_data,
    merge_tags,
)
from dstack._internal.core.backends.base.offers import (
    OfferModifier,
    get_catalog_offers,
    get_offers_disk_modifier,
)
from dstack._internal.core.backends.nebius import resources
from dstack._internal.core.backends.nebius.models import (
    NebiusConfig,
    NebiusOfferBackendData,
    NebiusServiceAccountCreds,
)
from dstack._internal.core.errors import (
    BackendError,
    NoCapacityError,
    NotYetTerminated,
    ProvisioningError,
)
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.common import CoreModel
from dstack._internal.core.models.instances import (
    InstanceAvailability,
    InstanceConfiguration,
    InstanceOffer,
    InstanceOfferWithAvailability,
)
from dstack._internal.core.models.placement import (
    PlacementGroup,
    PlacementGroupProvisioningData,
    PlacementStrategy,
)
from dstack._internal.core.models.resources import Memory, Range
from dstack._internal.core.models.runs import JobProvisioningData, Requirements
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)
CONFIGURABLE_DISK_SIZE = Range[Memory](
    min=Memory.parse("40GB"),  # min for the ubuntu24.04-cuda13.0 image
    max=Memory.parse("8192GB"),  # max for the NETWORK_SSD disk type
)
WAIT_FOR_DISK_TIMEOUT = 20
WAIT_FOR_PRICING_POLICY_TIMEOUT = 120
WAIT_FOR_INSTANCE_TIMEOUT = 30
WAIT_FOR_INSTANCE_UPDATE_INTERVAL = 2.5
DELETE_INSTANCE_TIMEOUT = 25
DOCKER_DAEMON_CONFIG = {
    "runtimes": {"nvidia": {"args": [], "path": "nvidia-container-runtime"}},
    # Workaround for https://github.com/NVIDIA/nvidia-container-toolkit/issues/48
    "exec-opts": ["native.cgroupdriver=cgroupfs"],
}
SETUP_COMMANDS = [
    'sed -i "s/.*AllowTcpForwarding.*/AllowTcpForwarding yes/g" /etc/ssh/sshd_config',
    "service ssh restart",
    f"echo {shlex.quote(json.dumps(DOCKER_DAEMON_CONFIG))} > /etc/docker/daemon.json",
    "service docker restart",
]
SUPPORTED_PLATFORMS = [
    "gpu-h100-sxm",
    "gpu-h200-sxm",
    "gpu-b200-sxm",
    "gpu-b200-sxm-a",
    "gpu-l40s-a",
    "gpu-l40s-d",
    "gpu-rtx6000",
    "gpu-rtx6000-a",
    "cpu-d3",
    "cpu-e2",
]


class NebiusCompute(
    ComputeWithAllOffersCached,
    ComputeWithCreateInstanceSupport,
    ComputeWithPrivilegedSupport,
    ComputeWithInstanceVolumesSupport,
    ComputeWithMultinodeSupport,
    ComputeWithPlacementGroupSupport,
    Compute,
):
    def __init__(self, config: NebiusConfig):
        super().__init__()
        self.config = config
        self._subnet_id_cache: dict[str, str] = {}

    @cached_property
    def _sdk(self) -> SDK:
        assert isinstance(self.config.creds, NebiusServiceAccountCreds)
        return resources.make_sdk(self.config.creds)

    @cached_property
    def _region_to_project_id(self) -> dict[str, str]:
        return resources.get_region_to_project_id_map(
            self._sdk,
            configured_regions=self.config.regions,
            configured_project_ids=self.config.projects,
        )

    def _get_subnet_id(self, region: str) -> str:
        if region not in self._subnet_id_cache:
            self._subnet_id_cache[region] = resources.get_default_subnet(
                self._sdk, self._region_to_project_id[region]
            ).metadata.id
        return self._subnet_id_cache[region]

    def get_all_offers_with_availability(self) -> List[InstanceOfferWithAvailability]:
        offers = get_catalog_offers(
            backend=BackendType.NEBIUS,
            locations=list(self._region_to_project_id),
        )
        result = []
        for offer in offers:
            if not self._allows_offer(offer):
                continue
            # The provider accepts three decimals per GPU. Apply this before job price filters.
            available = offer.with_availability(availability=InstanceAvailability.UNKNOWN)
            if _needs_pricing_policy(offer):
                available.price = float(_price_per_gpu(offer) * len(offer.instance.resources.gpus))
            result.append(available)
        return result

    def _allows_offer(self, offer: InstanceOffer) -> bool:
        if offer.backend != BackendType.NEBIUS or not _supported_instances(offer):
            return False
        if offer.instance.resources.spot is not True:
            return not self.config.spot_only
        if (
            not offer.instance.name.startswith("gpu-")
            or not offer.instance.resources.gpus
            or not math.isfinite(offer.price)
            or offer.price <= 0
        ):
            return False
        cap = self.config.spot_max_price_per_gpu
        if cap is None:
            return True
        return _needs_pricing_policy(offer) and _price_per_gpu(offer) <= Decimal(str(cap))

    def _validate_offer(self, offer: InstanceOffer) -> None:
        # A persisted or directly supplied offer may have bypassed the current catalog filters.
        if not self._allows_offer(offer):
            raise ProvisioningError("Offer violates the Nebius backend platform or spot policy")

    def get_offers_modifiers(
        self, requirements: Requirements, full_offers: bool
    ) -> Iterable[OfferModifier]:
        return [get_offers_disk_modifier(CONFIGURABLE_DISK_SIZE, requirements)]

    def create_instance(
        self,
        instance_offer: InstanceOfferWithAvailability,
        instance_config: InstanceConfiguration,
        placement_group: Optional[PlacementGroup],
    ) -> JobProvisioningData:
        self._validate_offer(instance_offer)
        # NOTE: This method can block for a long time as it waits for the boot disk to be created
        # and the instance to enter the STARTING state. This has to be done in create_instance so
        # that we can handle quota and availability errors that may occur even after creating an
        # instance.
        instance_name = generate_unique_instance_name(instance_config)
        platform, preset = instance_offer.instance.name.split()
        cluster_id = None
        if placement_group:
            assert placement_group.provisioning_data is not None
            backend_data = NebiusPlacementGroupBackendData.load(
                placement_group.provisioning_data.backend_data
            )
            if backend_data.cluster is not None:
                cluster_id = backend_data.cluster.id

        labels = {
            "owner": "dstack",
            "dstack_project": instance_config.project_name.lower(),
            "dstack_name": instance_config.instance_name,
            "dstack_user": instance_config.user.lower(),
        }
        labels = merge_tags(
            base_tags=labels,
            backend_tags=self.config.tags,
            resource_tags=instance_config.tags,
        )
        labels = resources.filter_invalid_labels(labels)
        project_id = self._region_to_project_id[instance_offer.region]
        policy = None
        create_disk_op = None
        create_instance_op = None
        try:
            if _needs_pricing_policy(instance_offer):
                policy_name = f"dstack{uuid4().hex}"
                max_price = _price_per_gpu(instance_offer)
                op = resources.create_pricing_policy(
                    self._sdk, policy_name, project_id, platform, str(max_price)
                )
                policy = NebiusOwnedPricingPolicy(
                    id=op.resource_id, name=policy_name, project_id=project_id
                )
                resources.wait_for_operation(op, timeout=WAIT_FOR_PRICING_POLICY_TIMEOUT)
                if not op.successful():
                    raise ProvisioningError("Nebius pricing policy creation failed")
                policy.validate_price(self._sdk, platform, max_price)
            create_disk_op = resources.create_disk(
                sdk=self._sdk,
                name=instance_name,
                project_id=project_id,
                size_mib=instance_offer.instance.resources.disk.size_mib,
                image_family="ubuntu24.04-cuda13.0",
                labels=labels,
            )
            logger.debug("Blocking until disk %s is created", create_disk_op.resource_id)
            resources.wait_for_operation(create_disk_op, timeout=WAIT_FOR_DISK_TIMEOUT)
            if not create_disk_op.successful():
                raw_op = create_disk_op.raw()
                raise ProvisioningError(
                    f"Create disk operation failed. Message: {raw_op.status.message}."
                    f" Details: {raw_op.status.details}"
                )
            create_instance_op = resources.create_instance(
                sdk=self._sdk,
                name=instance_name,
                project_id=project_id,
                user_data=get_user_data(
                    instance_config.get_public_keys(),
                    backend_specific_commands=SETUP_COMMANDS,
                ),
                platform=platform,
                preset=preset,
                cluster_id=cluster_id,
                disk_id=create_disk_op.resource_id,
                subnet_id=self._get_subnet_id(instance_offer.region),
                preemptible=instance_offer.instance.resources.spot,
                pricing_policy_id=policy.id if policy is not None else None,
                labels=labels,
            )
            _wait_for_instance(self._sdk, create_instance_op)
        except BaseException:
            instance_deleted = create_instance_op is None
            if create_instance_op is not None:
                try:
                    with resources.ignore_errors([StatusCode.NOT_FOUND]):
                        delete_instance_op = resources.delete_instance(
                            self._sdk, create_instance_op.resource_id
                        )
                        resources.wait_for_operation(
                            delete_instance_op, timeout=DELETE_INSTANCE_TIMEOUT
                        )
                        if not delete_instance_op.successful():
                            raise ProvisioningError("Nebius instance deletion failed")
                    instance_deleted = True
                except Exception as e:
                    logger.exception(
                        "Could not delete instance %s: %s", create_instance_op.resource_id, e
                    )
            if create_disk_op is not None and instance_deleted:
                try:
                    with resources.ignore_errors([StatusCode.NOT_FOUND]):
                        resources.delete_disk(self._sdk, create_disk_op.resource_id)
                except Exception as e:
                    logger.exception(
                        "Could not delete boot disk %s: %s", create_disk_op.resource_id, e
                    )
            if policy is not None and instance_deleted:
                try:
                    policy.delete(self._sdk)
                except Exception:
                    logger.exception("Could not delete pricing policy %s", policy.id)
            elif policy is not None:
                logger.error("Keeping pricing policy %s until VM deletion is confirmed", policy.id)
            raise
        return JobProvisioningData(
            backend=instance_offer.backend,
            instance_type=instance_offer.instance,
            instance_id=create_instance_op.resource_id,
            hostname=None,
            region=instance_offer.region,
            price=instance_offer.price,
            ssh_port=22,
            username="ubuntu",
            dockerized=True,
            backend_data=NebiusInstanceBackendData(
                boot_disk_id=create_disk_op.resource_id, pricing_policy=policy
            ).json(),
        )

    def update_provisioning_data(
        self, provisioning_data, project_ssh_public_key, project_ssh_private_key
    ):
        instance = resources.get_instance(self._sdk, provisioning_data.instance_id)
        if not instance.status.network_interfaces:
            return
        interface = instance.status.network_interfaces[0]
        provisioning_data.hostname, _ = interface.public_ip_address.address.split("/")
        provisioning_data.internal_ip, _ = interface.ip_address.address.split("/")

    def terminate_instance(
        self, instance_id: str, region: str, backend_data: Optional[str] = None
    ):
        backend_data_parsed = NebiusInstanceBackendData.load(backend_data)
        try:
            instance = resources.get_instance(self._sdk, instance_id)
        except RequestError as e:
            if e.status.code != StatusCode.NOT_FOUND:
                raise
            instance = None
        if instance is not None:
            if instance.status.state != instance.status.InstanceState.DELETING:
                resources.delete_instance(self._sdk, instance_id)
                raise NotYetTerminated(
                    "Requested instance deletion."
                    " Will wait for deletion before deleting the boot disk."
                    f" Instance state was: {instance.status.state.name}"
                )
            else:
                raise NotYetTerminated(
                    "Waiting for instance deletion before deleting the boot disk."
                    f" Instance state: {instance.status.state.name}"
                )
        with resources.ignore_errors([StatusCode.NOT_FOUND]):
            resources.delete_disk(self._sdk, backend_data_parsed.boot_disk_id)
        if backend_data_parsed.pricing_policy is not None:
            backend_data_parsed.pricing_policy.delete(self._sdk)

    def create_placement_group(
        self,
        placement_group: PlacementGroup,
        master_instance_offer: InstanceOffer,
    ) -> PlacementGroupProvisioningData:
        self._validate_offer(master_instance_offer)
        assert placement_group.configuration.placement_strategy == PlacementStrategy.CLUSTER
        master_instance_offer_backend_data: NebiusOfferBackendData = (
            NebiusOfferBackendData.__response__.parse_obj(master_instance_offer.backend_data)
        )
        fabrics = list(master_instance_offer_backend_data.fabrics)
        if self.config.fabrics is not None:
            fabrics = [f for f in fabrics if f in self.config.fabrics]
        placement_group_backend_data = NebiusPlacementGroupBackendData(cluster=None)
        # Only create a Nebius cluster if the instance supports it.
        # For other instances, return dummy PlacementGroupProvisioningData.
        if fabrics:
            fabric = random.choice(fabrics)
            op = resources.create_cluster(
                self._sdk,
                name=placement_group.name,
                project_id=self._region_to_project_id[placement_group.configuration.region],
                fabric=fabric,
            )
            placement_group_backend_data.cluster = NebiusClusterBackendData(
                id=op.resource_id,
                fabric=fabric,
            )
        return PlacementGroupProvisioningData(
            backend=BackendType.NEBIUS,
            backend_data=placement_group_backend_data.json(),
        )

    def delete_placement_group(self, placement_group: PlacementGroup) -> None:
        assert placement_group.provisioning_data is not None
        backend_data = NebiusPlacementGroupBackendData.load(
            placement_group.provisioning_data.backend_data
        )
        if backend_data.cluster is not None:
            with resources.ignore_errors([StatusCode.NOT_FOUND]):
                resources.delete_cluster(self._sdk, backend_data.cluster.id)

    def is_suitable_placement_group(
        self,
        placement_group: PlacementGroup,
        instance_offer: InstanceOffer,
    ) -> bool:
        if placement_group.configuration.region != instance_offer.region:
            return False
        assert placement_group.provisioning_data is not None
        placement_group_backend_data = NebiusPlacementGroupBackendData.load(
            placement_group.provisioning_data.backend_data
        )
        instance_offer_backend_data: NebiusOfferBackendData = (
            NebiusOfferBackendData.__response__.parse_obj(instance_offer.backend_data)
        )
        return (
            placement_group_backend_data.cluster is None
            or placement_group_backend_data.cluster.fabric in instance_offer_backend_data.fabrics
        )


class NebiusOwnedPricingPolicy(CoreModel):
    id: str
    name: str
    project_id: str

    def _read(self, sdk: SDK) -> PricingPolicy:
        policy = resources.get_pricing_policy(sdk, self.id)
        if (
            not self.id
            or policy.metadata.id != self.id
            or policy.metadata.parent_id != self.project_id
            or policy.metadata.name != self.name
        ):
            raise ProvisioningError("Nebius pricing policy ownership mismatch")
        return policy

    def validate_price(self, sdk: SDK, platform: str, max_price: Decimal) -> None:
        policy = self._read(sdk)
        try:
            actual = Decimal(policy.spec.pricing.max_price_v1.max_price)
        except (InvalidOperation, AttributeError, TypeError):
            raise ProvisioningError("Missing or invalid Nebius pricing policy price") from None
        if (
            not actual.is_finite()
            or actual != max_price
            or policy.status.currency.lower() != "usd"
            or policy.spec.compute_instance_spec.v1.platform != platform
            or policy.status.state != PricingPolicyStatus.State.STATE_ACTIVE
        ):
            raise ProvisioningError("Nebius pricing policy does not match the requested USD cap")
        if policy.status.scheduling_state != (
            PricingPolicyStatus.SchedulingState.SCHEDULING_STATE_ALLOWED
        ):
            raise NoCapacityError("Nebius spot pricing policy does not permit scheduling")

    def delete(self, sdk: SDK) -> None:
        with resources.ignore_errors([StatusCode.NOT_FOUND]):
            policy = self._read(sdk)
            if policy.status.running_vm_count:
                raise NotYetTerminated("Waiting for Nebius pricing policy to become unused")
            if policy.status.state == PricingPolicyStatus.State.STATE_DELETING:
                raise NotYetTerminated("Waiting for Nebius pricing policy deletion")
            op = resources.delete_pricing_policy(sdk, self.id)
            resources.wait_for_operation(op, timeout=DELETE_INSTANCE_TIMEOUT)
            if not op.successful():
                raise NotYetTerminated("Nebius pricing policy deletion failed")


class NebiusInstanceBackendData(CoreModel):
    boot_disk_id: str
    pricing_policy: Optional[NebiusOwnedPricingPolicy] = None

    @classmethod
    def load(cls, raw: Optional[str]) -> "NebiusInstanceBackendData":
        assert raw is not None
        return cls.__response__.parse_raw(raw)


class NebiusClusterBackendData(CoreModel):
    id: str
    fabric: str


class NebiusPlacementGroupBackendData(CoreModel):
    cluster: Optional[NebiusClusterBackendData]

    @classmethod
    def load(cls, raw: Optional[str]) -> "NebiusPlacementGroupBackendData":
        assert raw is not None
        return cls.__response__.parse_raw(raw)


def _wait_for_instance(sdk: SDK, op: SDKOperation[Operation]) -> None:
    start = time.monotonic()
    while True:
        if op.done() and not op.successful():
            raise ProvisioningError(
                f"Create instance operation failed. Message: {op.raw().status.message}."
                f" Details: {op.raw().status.details}"
            )
        instance = resources.get_instance(sdk, op.resource_id)
        if instance.status.state in [
            instance.status.InstanceState.STARTING,
            instance.status.InstanceState.RUNNING,
        ]:
            break
        if time.monotonic() - start > WAIT_FOR_INSTANCE_TIMEOUT:
            raise BackendError(
                f"Instance {instance.metadata.id} did not start booting in time."
                f" Status: {instance.status.state.name}"
            )
        logger.debug(
            "Waiting for instance %s. Status: %s. Operation status: %s",
            instance.metadata.name,
            instance.status.state.name,
            op.status(),
        )
        time.sleep(WAIT_FOR_INSTANCE_UPDATE_INTERVAL)
        resources.LOOP.await_(
            op.update(
                per_retry_timeout=resources.REQUEST_TIMEOUT,
                auth_options=resources.REQUEST_AUTH_OPTIONS,
            )
        )


def _supported_instances(offer: InstanceOffer) -> bool:
    parts = offer.instance.name.split()
    return (
        len(parts) == 2
        and parts[0] in SUPPORTED_PLATFORMS
        and offer.instance.resources.cpu_arch in (None, CPUArchitecture.X86)
    )


def _needs_pricing_policy(offer: InstanceOffer) -> bool:
    return (
        offer.instance.resources.spot
        and offer.backend_data.get("is_preemptible_flat_rate") is not True
    )


def _price_per_gpu(offer: InstanceOffer) -> Decimal:
    price = Decimal(str(offer.price)) / len(offer.instance.resources.gpus)
    return price.quantize(Decimal("0.001"), rounding=ROUND_CEILING)
