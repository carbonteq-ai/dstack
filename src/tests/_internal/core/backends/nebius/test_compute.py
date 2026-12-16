import json
from unittest.mock import Mock, patch

import pytest
from gpuhunt import CPUArchitecture
from nebius.aio.service_error import RequestError, RequestStatusExtended, StatusCode
from nebius.api.nebius.billing.v1 import (
    CreatePricingPolicyRequest,
    PricingPolicy,
    PricingPolicyStatus,
)
from nebius.api.nebius.common.v1 import ResourceMetadata
from nebius.api.nebius.compute.v1 import (
    CreateInstanceRequest,
    InstanceRecoveryPolicy,
    PreemptibleSpec,
)
from pydantic import ValidationError

from dstack._internal.core.backends.models import BackendInfo
from dstack._internal.core.backends.nebius import compute, resources
from dstack._internal.core.backends.nebius.compute import NebiusCompute, NebiusInstanceBackendData
from dstack._internal.core.backends.nebius.configurator import NebiusConfigurator
from dstack._internal.core.backends.nebius.models import (
    NebiusBackendConfig,
    NebiusBackendConfigWithCreds,
    NebiusConfig,
    NebiusServiceAccountCreds,
)
from dstack._internal.core.errors import (
    BackendInvalidCredentialsError,
    ConfigurationError,
    NoCapacityError,
    NotYetTerminated,
    ProvisioningError,
)
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.instances import (
    Gpu,
    InstanceAvailability,
    InstanceConfiguration,
    InstanceOffer,
    InstanceOfferWithAvailability,
    InstanceType,
    Resources,
)
from dstack._internal.core.models.provisioning_preconditions import (
    HTTPBearerCredentials,
    HTTPImageReadinessConfig,
)
from dstack._internal.core.models.resources import ResourcesSpec
from dstack._internal.core.models.runs import Requirements

CREDS = NebiusServiceAccountCreds(
    service_account_id="service-account", public_key_id="key", private_key_content="fake"
)
CONFIG = InstanceConfiguration(project_name="project", instance_name="job", user="me", ssh_keys=[])


class TestNebiusBackendConfig:
    @pytest.mark.parametrize("has_guard", [False, True])
    def test_rejects_incomplete_readiness_config(self, has_guard):
        creds = CREDS.copy()
        if not has_guard:
            creds.provisioning_precondition = HTTPBearerCredentials(bearer_token="guard-secret")
        config = NebiusBackendConfigWithCreds(
            creds=creds,
            provisioning_precondition=HTTPImageReadinessConfig(url="https://example.test")
            if has_guard
            else None,
        )
        configurator = NebiusConfigurator()
        with pytest.raises(ConfigurationError, match="provisioning_precondition"):
            configurator.validate_config(config, default_creds_enabled=False)
        with pytest.raises(ConfigurationError, match="provisioning_precondition"):
            configurator.create_backend("main", config)

    def test_readiness_token_only_in_auth(self):
        creds = CREDS.copy()
        creds.provisioning_precondition = HTTPBearerCredentials(bearer_token="guard-secret")
        config = NebiusBackendConfigWithCreds(
            creds=creds,
            provisioning_precondition=HTTPImageReadinessConfig(url="https://example.test"),
        )
        configurator = NebiusConfigurator()
        record = configurator.create_backend("main", config)
        public = configurator.get_backend_config_without_creds(record)
        assert public.provisioning_precondition == config.provisioning_precondition
        assert "guard-secret" not in public.json()
        assert "guard-secret" not in record.config
        assert "guard-secret" in record.auth
        resolved = configurator.get_backend(record).get_image_readiness_precondition()
        assert resolved.credentials.bearer_token == "guard-secret"
        # A damaged auth record must not silently disable the guard.
        record.auth = CREDS.json()
        with pytest.raises(ConfigurationError, match="bearer credentials"):
            configurator.get_backend(record).get_image_readiness_precondition()

    @pytest.mark.parametrize("value", [0, 1, None, "true", "false"])
    def test_spot_only_is_strict(self, value):
        with pytest.raises(ValidationError):
            NebiusBackendConfig(spot_only=value)

    @pytest.mark.parametrize("value", [0, -1, True, "2", float("inf"), float("nan")])
    def test_price_is_positive_finite_number(self, value):
        with pytest.raises(ValidationError):
            NebiusBackendConfig(spot_max_price_per_gpu=value)

    def test_stored_record_and_client_roundtrip(self):
        configurator = NebiusConfigurator()
        config = NebiusBackendConfigWithCreds(
            creds=CREDS, spot_only=True, spot_max_price_per_gpu=2
        )
        record = configurator.create_backend("main", config)
        assert "creds" not in json.loads(record.config)
        assert "spot_only" not in json.loads(record.auth)
        public = configurator.get_backend_config_without_creds(record)
        response = BackendInfo.__response__.parse_obj({"name": "nebius", "config": public.dict()})
        for restored in (
            response.config,
            configurator.get_backend_config_with_creds(record),
            configurator.get_backend(record).compute().config,
        ):
            assert restored.spot_only is True
            assert restored.spot_max_price_per_gpu == 2.0
        record.config = '{"type": "nebius"}'
        legacy = configurator.get_backend(record).compute().config
        assert configurator.get_backend(record).get_image_readiness_precondition() is None
        assert legacy.spot_only is False
        assert legacy.spot_max_price_per_gpu is None


def _offer(platform="gpu-h200-sxm", spot=True, price=1.5, count=1, flat=False):
    rtx = platform.startswith("gpu-rtx6000")
    gpu = Gpu(name="RTXPRO6000" if rtx else "H200", memory_mib=(96 if rtx else 141) * 1024)
    preset = "1gpu-24vcpu-218gb" if rtx else f"{count}gpu-{16 * count}vcpu-{200 * count}gb"
    return InstanceOfferWithAvailability(
        backend=BackendType.NEBIUS,
        instance=InstanceType(
            name=f"{platform} {preset}",
            resources=Resources(cpus=16, memory_mib=204800, gpus=[gpu] * count, spot=spot),
        ),
        region="us-central1",
        price=price,
        availability=InstanceAvailability.UNKNOWN,
        backend_data={"is_preemptible_flat_rate": flat},
    )


@pytest.fixture
def backend():
    backend = NebiusCompute(NebiusConfig(creds=CREDS, spot_only=True, spot_max_price_per_gpu=2))
    backend._sdk = Mock()
    backend._region_to_project_id = {"us-central1": "project-id"}
    backend._subnet_id_cache = {"us-central1": "subnet"}
    return backend


@pytest.fixture
def provider(monkeypatch):
    # Exercise actual SDK request construction. Only replace the transport and operations.
    provider = Mock()
    monkeypatch.setattr(resources, "PricingPolicyServiceClient", lambda sdk: provider.policies)
    monkeypatch.setattr(resources, "InstanceServiceClient", lambda sdk: provider.instances)
    monkeypatch.setattr(resources, "DiskServiceClient", lambda sdk: provider.disks)
    monkeypatch.setattr(resources.LOOP, "await_", lambda operation: operation)
    monkeypatch.setattr(compute, "_wait_for_instance", provider.wait_for_instance)
    monkeypatch.setattr(compute, "get_user_data", lambda *args, **kwargs: "cloud-init")
    provider.policies.create.return_value.resource_id = "policy-id"
    provider.disks.create.return_value.resource_id = "disk-id"
    provider.instances.create.return_value.resource_id = "instance-id"
    provider.status = PricingPolicyStatus(
        state=PricingPolicyStatus.State.STATE_ACTIVE,
        scheduling_state=PricingPolicyStatus.SchedulingState.SCHEDULING_STATE_ALLOWED,
        currency="USD",
    )
    provider.owner_name = None

    def read_policy(request, **kwargs):
        created = provider.policies.create.call_args.args[0]
        return PricingPolicy(
            metadata=ResourceMetadata(
                id=request.id,
                name=provider.owner_name or created.metadata.name,
                parent_id=created.metadata.parent_id,
            ),
            spec=created.spec,
            status=provider.status,
        )

    provider.policies.get.side_effect = read_policy
    return provider


class TestScopedProjects:
    @pytest.fixture
    def project_api(self, monkeypatch):
        api = Mock()
        monkeypatch.setattr(resources, "ProjectServiceClient", lambda sdk: api)
        monkeypatch.setattr(resources, "TenantServiceClient", Mock(side_effect=AssertionError))
        monkeypatch.setattr(resources.LOOP, "await_", lambda request: request)
        api.list.side_effect = AssertionError("Listing all projects is forbidden")
        return api

    def test_config_and_compute_read_only_selected_projects(self, project_api, monkeypatch):
        regions = {"project-a": "eu-south1", "project-b": "us-central1"}

        def read_project(request, **kwargs):
            assert kwargs["per_retry_timeout"] == resources.REQUEST_TIMEOUT
            assert kwargs["auth_options"] == resources.REQUEST_AUTH_OPTIONS
            return Mock(metadata=Mock(id=request.id), status=Mock(region=regions[request.id]))

        project_api.get.side_effect = read_project
        monkeypatch.setattr(resources, "make_sdk", lambda creds: Mock())
        cfg = NebiusBackendConfigWithCreds(
            creds=CREDS, projects=list(regions), regions=["eu-south1"]
        )
        configurator = NebiusConfigurator()
        configurator.validate_config(cfg, default_creds_enabled=False)
        backend = configurator.get_backend(configurator.create_backend("test", cfg)).compute()
        assert backend._region_to_project_id == {"eu-south1": "project-a"}
        assert [call.args[0].id for call in project_api.get.call_args_list] == list(regions) * 2
        project_api.list.assert_not_called()

    @pytest.mark.parametrize("code", [StatusCode.PERMISSION_DENIED, StatusCode.NOT_FOUND])
    def test_access_failure_never_falls_back(self, project_api, code):
        project_api.get.side_effect = RequestError(
            RequestStatusExtended(code, "denied", [], "", "", [])
        )
        with pytest.raises(RequestError):
            resources.get_region_to_project_id_map(Mock(), None, ["project-id"])
        project_api.list.assert_not_called()

    @pytest.mark.parametrize("ids", [[], ["  "], ["project-a"]])
    def test_reject_invalid_or_mismatched_project(self, project_api, ids):
        project_api.get.return_value = Mock(metadata=Mock(id="other-project"))
        with pytest.raises(BackendInvalidCredentialsError):
            resources.get_region_to_project_id_map(Mock(), None, ids)


class TestNebiusCompute:
    @pytest.mark.parametrize("full_offers", [False, True])
    def test_cached_offers_respect_backend_and_job_limits(self, backend, full_offers):
        catalog = [
            _offer(spot=False),
            _offer(price=2.0001),
            _offer(price=1.5001),
            _offer("gpu-rtx6000"),
            _offer("gpu-rtx6000-a", price=2),
            _offer("unknown"),
            _offer(flat=True),
        ]
        raw = [InstanceOffer.__response__.parse_obj(offer) for offer in catalog]
        with patch.object(compute, "get_catalog_offers", return_value=raw) as query:
            for spot, price, expected in [
                (False, 2.0, []),
                (True, 1.5005, [1.5]),
                (None, 2.0, [1.501, 1.5, 2]),
            ]:
                req = Requirements(resources=ResourcesSpec(), spot=spot, max_price=price)
                offers = list(backend.get_offers(req, full_offers=full_offers))
                assert [offer.price for offer in offers] == expected
                assert all(offer.instance.resources.spot for offer in offers)
            query.assert_called_once()

    @pytest.mark.parametrize(
        "offer",
        [
            _offer(spot=False),
            _offer(price=2.001),
            _offer(price=float("nan")),
            _offer("unsupported"),
            _offer(flat=True),
            _offer(count=0),
        ],
    )
    def test_bypassed_filters_fail_before_any_provider_call(self, backend, provider, offer):
        with pytest.raises(ProvisioningError, match="spot policy"):
            backend.create_instance(offer, CONFIG, None)
        with pytest.raises(ProvisioningError, match="spot policy"):
            backend.create_placement_group(Mock(), offer)
        assert provider.mock_calls == []

    @pytest.mark.parametrize(
        ("offer", "price"),
        [
            (_offer(price=2), "2.000"),
            (_offer("gpu-rtx6000"), "1.500"),
            (_offer("gpu-rtx6000-a"), "1.500"),
            (_offer(count=8, price=12.4), "1.550"),
        ],
    )
    def test_spot_request_and_termination(self, backend, provider, offer, price):
        result = backend.create_instance(offer, CONFIG, None)
        policy = provider.policies.create.call_args.args[0]
        assert isinstance(policy, CreatePricingPolicyRequest)
        assert policy.metadata.parent_id == "project-id"
        assert policy.metadata.name.isalnum()
        assert policy.spec.pricing.max_price_v1.max_price == price
        assert policy.spec.compute_instance_spec.v1.platform == offer.instance.name.split()[0]
        request = provider.instances.create.call_args.args[0]
        assert isinstance(request, CreateInstanceRequest)
        spec = CreateInstanceRequest.FromString(request.SerializeToString()).spec
        assert spec.HasField("preemptible")
        assert spec.preemptible.on_preemption == PreemptibleSpec.PreemptionPolicy.STOP
        assert spec.recovery_policy == InstanceRecoveryPolicy.FAIL
        assert spec.WhichOneof("pricing_model") == "spot_pricing_policy"
        assert spec.spot_pricing_policy.id == "policy-id"
        stored = NebiusInstanceBackendData.load(result.backend_data)
        assert stored.pricing_policy.id == "policy-id"
        assert stored.boot_disk_id == "disk-id"
        provider.instances.get.side_effect = RequestError(
            RequestStatusExtended(StatusCode.NOT_FOUND, "missing", [], "", "", [])
        )
        backend.terminate_instance(result.instance_id, result.region, result.backend_data)
        assert provider.policies.delete.call_args.args[0].id == "policy-id"
        assert provider.disks.delete.call_args.args[0].id == "disk-id"

    def test_default_allows_on_demand_with_no_policy(self, backend, provider):
        backend.config = NebiusConfig(creds=CREDS)
        backend.create_instance(_offer(spot=False), CONFIG, None)
        spec = provider.instances.create.call_args.args[0].spec
        assert not spec.HasField("preemptible")
        assert not spec.HasField("spot_pricing_policy")
        provider.policies.create.assert_not_called()

    def test_rejects_unsupported_architecture(self, backend, provider):
        offer = _offer()
        offer.instance.resources.cpu_arch = CPUArchitecture.ARM
        with pytest.raises(ProvisioningError):
            backend.create_instance(offer, CONFIG, None)
        assert provider.mock_calls == []

    def test_unexpected_provider_price_fails_before_disk(self, backend, provider):
        read_policy = provider.policies.get.side_effect

        def wrong_price(*args, **kwargs):
            policy = read_policy(*args, **kwargs)
            policy.spec.pricing.max_price_v1.max_price = "2.001"
            return policy

        provider.policies.get.side_effect = wrong_price
        with pytest.raises(ProvisioningError, match="USD"):
            backend.create_instance(_offer(), CONFIG, None)
        provider.disks.create.assert_not_called()
        provider.policies.delete.assert_called_once()

    def test_provider_currency_and_normalized_decimal(self, backend, provider):
        provider.status.currency = "usd"
        read_policy = provider.policies.get.side_effect

        def normalized_price(*args, **kwargs):
            policy = read_policy(*args, **kwargs)
            policy.spec.pricing.max_price_v1.max_price = "1.38"
            return policy

        provider.policies.get.side_effect = normalized_price
        backend.create_instance(_offer("gpu-rtx6000-a", price=1.38), CONFIG, None)
        provider.instances.create.assert_called_once()

    @pytest.mark.parametrize("currency", ["EUR", "eur", "", "usd ", "usdt"])
    def test_wrong_currency_stops_before_disk(self, backend, provider, currency):
        provider.status.currency = currency
        with pytest.raises(ProvisioningError, match="USD"):
            backend.create_instance(_offer(), CONFIG, None)
        provider.disks.create.assert_not_called()
        provider.policies.delete.assert_called_once()

    def test_blocked_price_never_falls_back(self, backend, provider):
        provider.status.scheduling_state = (
            PricingPolicyStatus.SchedulingState.SCHEDULING_STATE_BLOCKED
        )
        with pytest.raises(NoCapacityError):
            backend.create_instance(_offer(), CONFIG, None)
        provider.disks.create.assert_not_called()
        provider.instances.create.assert_not_called()
        provider.policies.delete.assert_called_once()

    def test_never_deletes_foreign_policy(self, backend, provider):
        provider.owner_name = "someoneelse"
        with pytest.raises(ProvisioningError, match="ownership"):
            backend.create_instance(_offer(), CONFIG, None)
        provider.disks.create.assert_not_called()
        provider.policies.delete.assert_not_called()

    def test_vm_creation_failure_rolls_back_owned_resources(self, backend, provider):
        provider.instances.create.side_effect = NoCapacityError("no capacity")
        with pytest.raises(NoCapacityError):
            backend.create_instance(_offer(), CONFIG, None)
        provider.instances.create.assert_called_once()
        provider.disks.delete.assert_called_once()
        provider.policies.delete.assert_called_once()

    def test_vm_deletion_failure_keeps_attached_resources(self, backend, provider):
        provider.wait_for_instance.side_effect = TimeoutError()
        provider.instances.delete.return_value.successful.return_value = False
        with pytest.raises(TimeoutError):
            backend.create_instance(_offer(), CONFIG, None)
        provider.instances.delete.assert_called_once()
        provider.disks.delete.assert_not_called()
        provider.policies.delete.assert_not_called()

    def test_failed_disk_delete_keeps_termination_retryable(self, backend, provider):
        result = backend.create_instance(_offer(), CONFIG, None)
        gone = RequestError(RequestStatusExtended(StatusCode.NOT_FOUND, "gone", [], "", "", []))
        provider.instances.get.side_effect = gone
        op = provider.disks.delete.return_value
        op.successful.return_value = False
        with pytest.raises(NotYetTerminated, match="boot disk deletion"):
            backend.terminate_instance(result.instance_id, result.region, result.backend_data)
        op.done.assert_called_once()
        provider.policies.delete.assert_not_called()
        provider.disks.delete.side_effect = gone
        backend.terminate_instance(result.instance_id, result.region, result.backend_data)
        provider.policies.delete.assert_called_once()

    def test_legacy_termination_never_touches_policies(self, backend, provider):
        provider.instances.get.side_effect = RequestError(
            RequestStatusExtended(StatusCode.NOT_FOUND, "missing", [], "", "", [])
        )
        backend.terminate_instance("instance", "us-central1", '{"boot_disk_id":"disk-id"}')
        provider.policies.get.assert_not_called()
        provider.policies.delete.assert_not_called()
