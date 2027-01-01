"""Behavioral tests for the owner-facing saved-search removal operation."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Mapping
from datetime import datetime
from types import SimpleNamespace
from typing import NoReturn, Protocol, Self, TypedDict, cast

import pytest

from marketplace.discovery.application.saved_search_boundary_checks import (
    ActorRegistrationOutcome,
)
from marketplace.discovery.application.saved_search_ports import (
    SavedSearchRemovalCommitAck,
    SavedSearchRemovalFactory,
    SavedSearchRemovalSession,
    SavedSearchRemovalStageAck,
    SavedSearchUnavailableError,
)
from marketplace.discovery.application.saved_search_removal import (
    SavedSearchRemovalService,
)
from marketplace.discovery.domain.location import CityCatalogEntry, CityId
from marketplace.discovery.domain.saved_search import (
    SavedSearch,
    SavedSearchCriteria,
    SavedSearchId,
    SavedSearchValidationError,
)
from marketplace.identity.domain.legal import RequiredLegalVersions
from marketplace.identity.domain.user import RegisteredUser
from marketplace.identity.domain.values import (
    TelegramUserId,
    TrustedTelegramIdentity,
    UserId,
)


# The runtime fixture is loaded with run_path. Describe only its observed
# test-facing structural shape; it remains the same actual adapter.
class _ObservedRemovalSession(SavedSearchRemovalSession, Protocol):
    _active: bool
    _closed: bool
    _rolled_back: bool
    _private_stage: tuple[SavedSearch, SavedSearch] | None
    _observed_versions: RequiredLegalVersions | None
    _observed_users: dict[TelegramUserId, RegisteredUser | None]
    _observed_removal_access: dict[UserId, bool]
    _observed_records: dict[SavedSearchId, SavedSearch | None]


class _SavedSearchFixtureFields(TypedDict):
    saved_search_id: SavedSearchId
    owner_user_id: UserId
    criteria: SavedSearchCriteria
    name: str
    created_at: datetime


type _OwnedFixture = tuple[
    TrustedTelegramIdentity,
    RequiredLegalVersions,
    UserId,
    SavedSearchId,
    RegisteredUser,
    SavedSearch,
    SavedSearch,
    SimpleNamespace,
]
type _CurrentAuthority = tuple[
    RequiredLegalVersions | None, RegisteredUser | None, bool | None, SavedSearch | None
]


class ReadOnlyProbe:
    """Record acquisition without granting access to a store or any mutation."""

    def __init__(self) -> None:
        self.calls = 0

    def acquire(self) -> object:
        self.calls += 1
        return object()


def test_removal_rejects_invalid_input_before_acquisition() -> None:
    probe = ReadOnlyProbe()
    service = SavedSearchRemovalService(cast(SavedSearchRemovalFactory, probe.acquire))
    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    with pytest.raises(SavedSearchValidationError):
        try:
            asyncio.run(
                service.remove_saved_search(
                    actor=actor, saved_search_id=cast(SavedSearchId, None)
                )
            )
        finally:
            assert probe.calls == 0


def _incomplete_value[T](cls: type[T], **fields: object) -> T:
    """Construct only malformed, synthetic values without external resources."""
    value = object.__new__(cls)
    for key, field in fields.items():
        object.__setattr__(value, key, field)
    return value


def _assert_invalid_input(actor: object, saved_search_id: object) -> None:
    probe = ReadOnlyProbe()
    service = SavedSearchRemovalService(cast(SavedSearchRemovalFactory, probe.acquire))
    try:
        with pytest.raises(SavedSearchValidationError) as caught:
            asyncio.run(
                service.remove_saved_search(
                    actor=cast(TrustedTelegramIdentity, actor),
                    saved_search_id=cast(SavedSearchId, saved_search_id),
                )
            )
        assert caught.value.__cause__ is None
        assert caught.value.__context__ is None
    finally:
        assert probe.calls == 0


@pytest.mark.parametrize(
    "case",
    ["raw-string", "raw-uuid", "missing-uuid", "wrong-uuid-type", "uninitialized-uuid"],
)
def test_removal_rejects_invalid_input_before_acquisition_id_variants(
    case: str,
) -> None:
    from uuid import UUID

    values = {
        "raw-string": "not-a-uuid",
        "raw-uuid": UUID(int=1),
        "missing-uuid": _incomplete_value(SavedSearchId),
        "wrong-uuid-type": _incomplete_value(SavedSearchId, value=None),
        "uninitialized-uuid": _incomplete_value(
            SavedSearchId, value=_incomplete_value(UUID)
        ),
    }
    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    _assert_invalid_input(actor, values[case])


@pytest.mark.parametrize(
    "case",
    [
        "null-actor",
        "wrong-actor-type",
        "missing-nested-id",
        "null-nested-id",
        "missing-id-value",
        "non-positive-id-value",
        "wrong-username-type",
    ],
)
def test_removal_rejects_invalid_input_before_acquisition_actor(case: str) -> None:
    from uuid import UUID

    values = {
        "null-actor": None,
        "wrong-actor-type": "not-an-identity",
        "missing-nested-id": _incomplete_value(TrustedTelegramIdentity),
        "null-nested-id": _incomplete_value(
            TrustedTelegramIdentity, telegram_user_id=None, telegram_username=None
        ),
        "missing-id-value": _incomplete_value(
            TrustedTelegramIdentity,
            telegram_user_id=_incomplete_value(TelegramUserId),
            telegram_username=None,
        ),
        "non-positive-id-value": _incomplete_value(
            TrustedTelegramIdentity,
            telegram_user_id=_incomplete_value(TelegramUserId, value=0),
            telegram_username=None,
        ),
        "wrong-username-type": _incomplete_value(
            TrustedTelegramIdentity,
            telegram_user_id=TelegramUserId(1234),
            telegram_username=123,
        ),
    }
    _assert_invalid_input(values[case], SavedSearchId(UUID(int=1)))


class UnregisteredActorProbe:
    """Only a synthetic legal-versions and unregistered-identity observation."""

    def __init__(self) -> None:
        self.events: list[str] = []

    def acquire(self) -> UnregisteredActorProbe:
        self.events.append("factory")
        return self

    async def __aenter__(self) -> UnregisteredActorProbe:
        self.events.append("enter")
        return self

    async def __aexit__(self, *_: object) -> None:
        self.events.append("exit")

    @property
    def required_legal_versions(self) -> RequiredLegalVersions:
        from marketplace.identity.domain.legal import RequiredLegalVersions

        self.events.append("legal-versions")
        return RequiredLegalVersions("terms-test", "privacy-test")

    @property
    def identity_lookup(self) -> UnregisteredActorProbe:
        self.events.append("identity-port")
        return self

    async def get_by_telegram_user_id(self, user_id: TelegramUserId) -> None:
        assert user_id == TelegramUserId(1234)
        self.events.append("unregistered-identity")
        return None


def test_removal_requires_registered_current_actor() -> None:
    from uuid import UUID

    from marketplace.identity.application.ports import UnregisteredUserError

    probe = UnregisteredActorProbe()
    service = SavedSearchRemovalService(cast(SavedSearchRemovalFactory, probe.acquire))
    observed_error: str | None = None
    try:
        asyncio.run(
            service.remove_saved_search(
                actor=TrustedTelegramIdentity(TelegramUserId(1234), None),
                saved_search_id=SavedSearchId(UUID(int=1)),
            )
        )
    except UnregisteredUserError as caught:
        assert caught.__cause__ is None
        assert caught.__context__ is None
        observed_error = type(caught).__name__
    assert (probe.events, observed_error) == (
        [
            "factory",
            "enter",
            "legal-versions",
            "identity-port",
            "unregistered-identity",
            "exit",
        ],
        "UnregisteredUserError",
    )


@pytest.mark.parametrize(
    "missing_or_outdated",
    ["missing-terms", "missing-privacy", "outdated-terms", "outdated-privacy"],
)
def test_removal_requires_registered_current_actor_legal_records(
    missing_or_outdated: str,
) -> None:
    from datetime import UTC, datetime
    from uuid import UUID

    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchLegalRecordsRequiredError,
        SavedSearchUnavailableError,
    )
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    terms = (
        None
        if missing_or_outdated == "missing-terms"
        else TermsOfServiceAcceptance(
            "terms-old"
            if missing_or_outdated == "outdated-terms"
            else versions.terms_version,
            when,
        )
    )
    privacy = (
        None
        if missing_or_outdated == "missing-privacy"
        else PrivacyNoticeAcknowledgment(
            "privacy-old"
            if missing_or_outdated == "outdated-privacy"
            else versions.privacy_notice_version,
            when,
        )
    )
    user = RegisteredUser(
        user_id=UserId(UUID(int=2)),
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=terms,
        privacy_notice_acknowledgment=privacy,
    )

    class OwnLegalRecordProbe:
        """Only record this synthetic caller's own legal and identity data."""

        def __init__(self) -> None:
            self.events: list[str] = []

        def acquire(self) -> OwnLegalRecordProbe:
            self.events.append("factory")
            return self

        async def __aenter__(self) -> OwnLegalRecordProbe:
            self.events.append("enter")
            return self

        async def __aexit__(self, *_: object) -> None:
            self.events.append("exit")

        @property
        def required_legal_versions(self) -> RequiredLegalVersions:
            self.events.append("legal-versions")
            return versions

        @property
        def identity_lookup(self) -> OwnLegalRecordProbe:
            self.events.append("identity-port")
            return self

        async def get_by_telegram_user_id(
            self, user_id: TelegramUserId
        ) -> RegisteredUser:
            assert user_id == actor.telegram_user_id
            self.events.append("own-identity")
            return user

    probe = OwnLegalRecordProbe()
    service = SavedSearchRemovalService(cast(SavedSearchRemovalFactory, probe.acquire))
    observed_error: str | None = None
    try:
        asyncio.run(
            service.remove_saved_search(
                actor=actor, saved_search_id=SavedSearchId(UUID(int=1))
            )
        )
    except (
        SavedSearchLegalRecordsRequiredError,
        SavedSearchUnavailableError,
    ) as caught:
        assert caught.__cause__ is None
        assert caught.__context__ is None
        observed_error = type(caught).__name__
    assert probe.events == [
        "factory",
        "enter",
        "legal-versions",
        "identity-port",
        "own-identity",
        "exit",
    ]
    assert observed_error == "SavedSearchLegalRecordsRequiredError"


@pytest.mark.parametrize(
    "case",
    [
        "legal-wrong-type",
        "legal-missing-terms",
        "legal-invalid-privacy",
        "identity-wrong-type",
        "identity-missing-user-id",
        "identity-missing-terms",
        "identity-terms-naive-timestamp",
        "identity-privacy-invalid-timestamp",
    ],
)
def test_removal_requires_registered_current_actor_malformed_responses(
    case: str,
) -> None:
    from datetime import UTC, datetime
    from uuid import UUID

    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchUnavailableError,
    )
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    now = datetime(2026, 1, 1, tzinfo=UTC)
    own_fields: dict[str, object] = {
        "user_id": UserId(UUID(int=2)),
        "telegram_identity": actor,
        "terms_acceptance": TermsOfServiceAcceptance(versions.terms_version, now),
        "privacy_notice_acknowledgment": PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, now
        ),
    }
    legal_response: object = versions
    if case == "legal-wrong-type":
        legal_response = "not-required-versions"
    elif case == "legal-missing-terms":
        legal_response = _incomplete_value(
            RequiredLegalVersions,
            privacy_notice_version=versions.privacy_notice_version,
        )
    elif case == "legal-invalid-privacy":
        legal_response = _incomplete_value(
            RequiredLegalVersions,
            terms_version=versions.terms_version,
            privacy_notice_version=None,
        )
    elif case == "identity-missing-user-id":
        own_fields.pop("user_id")
    elif case == "identity-missing-terms":
        own_fields.pop("terms_acceptance")
    elif case == "identity-terms-naive-timestamp":
        own_fields["terms_acceptance"] = _incomplete_value(
            TermsOfServiceAcceptance,
            version=versions.terms_version,
            accepted_at=now.replace(tzinfo=None),
        )
    elif case == "identity-privacy-invalid-timestamp":
        own_fields["privacy_notice_acknowledgment"] = _incomplete_value(
            PrivacyNoticeAcknowledgment,
            version=versions.privacy_notice_version,
            acknowledged_at=None,
        )
    identity_response = (
        "not-a-registered-user"
        if case == "identity-wrong-type"
        else _incomplete_value(RegisteredUser, **own_fields)
    )

    class MalformedAuthorityProbe:
        """Synthetic observations only; no permission or resource operation."""

        def __init__(self) -> None:
            self.events: list[str] = []

        def acquire(self) -> MalformedAuthorityProbe:
            self.events.append("factory")
            return self

        async def __aenter__(self) -> MalformedAuthorityProbe:
            self.events.append("enter")
            return self

        async def __aexit__(self, *_: object) -> None:
            self.events.append("exit")

        @property
        def required_legal_versions(self) -> RequiredLegalVersions:
            self.events.append("legal-versions")
            return cast(RequiredLegalVersions, legal_response)

        @property
        def identity_lookup(self) -> MalformedAuthorityProbe:
            self.events.append("identity-port")
            return self

        async def get_by_telegram_user_id(
            self, user_id: TelegramUserId
        ) -> RegisteredUser:
            assert user_id == actor.telegram_user_id
            self.events.append("own-identity")
            return cast(RegisteredUser, identity_response)

    probe = MalformedAuthorityProbe()
    service = SavedSearchRemovalService(cast(SavedSearchRemovalFactory, probe.acquire))
    with pytest.raises(SavedSearchUnavailableError) as caught:
        asyncio.run(
            service.remove_saved_search(
                actor=actor, saved_search_id=SavedSearchId(UUID(int=1))
            )
        )
    assert type(caught.value) is SavedSearchUnavailableError
    assert caught.value.args == ("Saved search operation unavailable",)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert not getattr(caught.value, "__notes__", ())
    expected = ["factory", "enter", "legal-versions"]
    if case.startswith("identity-"):
        expected.extend(["identity-port", "own-identity"])
    assert probe.events == [*expected, "exit"]


def test_removal_denial_requires_current_permission_observation() -> None:
    from datetime import UTC, datetime
    from uuid import UUID

    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchAccessDeniedError,
        SavedSearchUnavailableError,
    )
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    owner = UserId(UUID(int=2))
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, when
        ),
    )

    class DeniedRemovalProbe:
        """Record own matching identity and denial, without target or store access."""

        def __init__(self) -> None:
            self.events: list[str] = []

        def acquire(self) -> DeniedRemovalProbe:
            self.events.append("factory")
            return self

        async def __aenter__(self) -> DeniedRemovalProbe:
            self.events.append("enter")
            return self

        async def __aexit__(self, *_: object) -> None:
            self.events.append("exit")

        @property
        def required_legal_versions(self) -> RequiredLegalVersions:
            self.events.append("legal-versions")
            return versions

        @property
        def identity_lookup(self) -> DeniedRemovalProbe:
            self.events.append("identity-port")
            return self

        async def get_by_telegram_user_id(
            self, user_id: TelegramUserId
        ) -> RegisteredUser:
            assert user_id == actor.telegram_user_id
            self.events.append("own-identity")
            return user

        @property
        def removal_access_policy(self) -> DeniedRemovalProbe:
            self.events.append("removal-policy")
            return self

        async def can_remove_saved_searches(self, user_id: UserId) -> bool:
            assert user_id == owner
            self.events.append("removal-denied")
            return False

    probe = DeniedRemovalProbe()
    service = SavedSearchRemovalService(cast(SavedSearchRemovalFactory, probe.acquire))
    observed_error: str | None = None
    try:
        asyncio.run(
            service.remove_saved_search(
                actor=actor, saved_search_id=SavedSearchId(UUID(int=1))
            )
        )
    except (SavedSearchAccessDeniedError, SavedSearchUnavailableError) as caught:
        assert caught.__cause__ is None
        assert caught.__context__ is None
        observed_error = type(caught).__name__
    assert (probe.events, observed_error) == (
        [
            "factory",
            "enter",
            "legal-versions",
            "identity-port",
            "own-identity",
            "removal-policy",
            "removal-denied",
            "exit",
        ],
        "SavedSearchAccessDeniedError",
    )


def _observe_synthetic_removal_decision(
    *,
    create_allowed: bool,
    read_allowed: bool,
    decision: object,
    policy_missing: bool = False,
) -> tuple[list[str], Exception]:
    from datetime import UTC, datetime
    from uuid import UUID

    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchAccessDeniedError,
        SavedSearchUnavailableError,
    )
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    owner = UserId(UUID(int=2))
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, when
        ),
    )

    class RemovalDecisionProbe:
        """Record only synthetic identity and separate permission observations."""

        def __init__(self) -> None:
            self.events: list[str] = []

        def acquire(self) -> RemovalDecisionProbe:
            self.events.append("factory")
            return self

        async def __aenter__(self) -> RemovalDecisionProbe:
            self.events.append("enter")
            return self

        async def __aexit__(self, *_: object) -> None:
            self.events.append("exit")

        @property
        def required_legal_versions(self) -> RequiredLegalVersions:
            self.events.append("legal-versions")
            return versions

        @property
        def identity_lookup(self) -> RemovalDecisionProbe:
            self.events.append("identity-port")
            return self

        async def get_by_telegram_user_id(
            self, user_id: TelegramUserId
        ) -> RegisteredUser:
            assert user_id == actor.telegram_user_id
            self.events.append("own-identity")
            return user

        @property
        def access_policy(self) -> RemovalDecisionProbe:
            self.events.append("create-read-policy")
            return self

        async def can_create_saved_search(self, user_id: UserId) -> bool:
            assert user_id == owner
            self.events.append("create-check")
            return create_allowed

        async def can_read_saved_searches(self, user_id: UserId) -> bool:
            assert user_id == owner
            self.events.append("read-check")
            return read_allowed

        @property
        def removal_access_policy(self) -> RemovalDecisionProbe:
            self.events.append("removal-policy")
            if policy_missing:
                raise AttributeError("Synthetic missing removal policy")
            return self

        async def can_remove_saved_searches(self, user_id: UserId) -> bool:
            assert user_id == owner
            self.events.append("removal-decision")
            return cast(bool, decision)

    probe = RemovalDecisionProbe()
    service = SavedSearchRemovalService(cast(SavedSearchRemovalFactory, probe.acquire))
    with pytest.raises(
        (SavedSearchAccessDeniedError, SavedSearchUnavailableError)
    ) as caught:
        asyncio.run(
            service.remove_saved_search(
                actor=actor, saved_search_id=SavedSearchId(UUID(int=1))
            )
        )
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert not getattr(caught.value, "__notes__", ())
    return probe.events, caught.value


@pytest.mark.parametrize("create_allowed", [False, True])
@pytest.mark.parametrize("read_allowed", [False, True])
def test_removal_permission_is_independent(
    create_allowed: bool, read_allowed: bool
) -> None:
    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchAccessDeniedError,
    )

    events, error = _observe_synthetic_removal_decision(
        create_allowed=create_allowed, read_allowed=read_allowed, decision=False
    )
    assert events == [
        "factory",
        "enter",
        "legal-versions",
        "identity-port",
        "own-identity",
        "removal-policy",
        "removal-decision",
        "exit",
    ]
    assert type(error) is SavedSearchAccessDeniedError
    assert error.args == ("Saved search removal is denied",)


@pytest.mark.parametrize(
    ("decision", "policy_missing"),
    [
        pytest.param(None, True, id="absent-policy"),
        pytest.param(None, False, id="null-decision"),
        pytest.param(0, False, id="integer-zero"),
        pytest.param(1, False, id="integer-one"),
        pytest.param("false", False, id="nonboolean-string"),
    ],
)
def test_removal_permission_malformed_decision_is_unavailable(
    decision: object, policy_missing: bool
) -> None:
    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchUnavailableError,
    )

    events, error = _observe_synthetic_removal_decision(
        create_allowed=True,
        read_allowed=True,
        decision=decision,
        policy_missing=policy_missing,
    )
    expected = [
        "factory",
        "enter",
        "legal-versions",
        "identity-port",
        "own-identity",
        "removal-policy",
    ]
    if not policy_missing:
        expected.append("removal-decision")
    assert events == [*expected, "exit"]
    assert type(error) is SavedSearchUnavailableError
    assert error.args == ("Saved search operation unavailable",)


def test_removal_checks_target_identity_before_content_missing() -> None:
    from datetime import UTC, datetime
    from uuid import UUID

    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchNotFoundError,
        SavedSearchUnavailableError,
    )
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    owner = UserId(UUID(int=2))
    missing_id = SavedSearchId(UUID(int=1))
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, when
        ),
    )

    class MissingTargetProbe:
        """Only a matching synthetic registration, permission and absent lookup."""

        def __init__(self) -> None:
            self.events: list[str] = []

        def acquire(self) -> MissingTargetProbe:
            self.events.append("factory")
            return self

        async def __aenter__(self) -> MissingTargetProbe:
            self.events.append("enter")
            return self

        async def __aexit__(self, *_: object) -> None:
            self.events.append("exit")

        @property
        def required_legal_versions(self) -> RequiredLegalVersions:
            self.events.append("legal-versions")
            return versions

        @property
        def identity_lookup(self) -> MissingTargetProbe:
            self.events.append("identity-port")
            return self

        async def get_by_telegram_user_id(
            self, user_id: TelegramUserId
        ) -> RegisteredUser:
            assert user_id == actor.telegram_user_id
            self.events.append("own-identity")
            return user

        @property
        def removal_access_policy(self) -> MissingTargetProbe:
            self.events.append("removal-policy")
            return self

        async def can_remove_saved_searches(self, user_id: UserId) -> bool:
            assert user_id == owner
            self.events.append("own-removal-permission")
            return True

        @property
        def saved_searches(self) -> MissingTargetProbe:
            self.events.append("target-port")
            return self

        async def get_by_id(self, saved_search_id: SavedSearchId) -> None:
            assert saved_search_id == missing_id
            self.events.append("missing-target")
            return None

    probe = MissingTargetProbe()
    service = SavedSearchRemovalService(cast(SavedSearchRemovalFactory, probe.acquire))
    observed_error: str | None = None
    try:
        asyncio.run(
            service.remove_saved_search(actor=actor, saved_search_id=missing_id)
        )
    except (SavedSearchNotFoundError, SavedSearchUnavailableError) as caught:
        assert caught.__cause__ is None
        assert caught.__context__ is None
        assert not getattr(caught, "__notes__", ())
        if isinstance(caught, SavedSearchNotFoundError):
            assert caught.args == ("Saved search not found",)
        observed_error = type(caught).__name__
    assert (probe.events, observed_error) == (
        [
            "factory",
            "enter",
            "legal-versions",
            "identity-port",
            "own-identity",
            "removal-policy",
            "own-removal-permission",
            "target-port",
            "missing-target",
            "exit",
        ],
        "SavedSearchNotFoundError",
    )


def test_removal_checks_target_identity_before_content_already_removed() -> None:
    from datetime import UTC, datetime, timedelta
    from uuid import UUID

    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchNotFoundError,
        SavedSearchUnavailableError,
    )
    from marketplace.discovery.domain.criteria import KeywordFilter
    from marketplace.discovery.domain.saved_search import (
        SavedSearch,
        SavedSearchCriteria,
    )
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    removed_at = when + timedelta(seconds=1)
    owner = UserId(UUID(int=2))
    requested_id = SavedSearchId(UUID(int=1))
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, when
        ),
    )
    # Already-removed synthetic snapshot, never a live persisted object.
    record = SavedSearch.restore(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=SavedSearchCriteria(keyword=KeywordFilter("fixture")),
        name=None,
        alerts_enabled=False,
        created_at=when,
        updated_at=removed_at,
        removed_at=removed_at,
    )
    assert record.is_removed

    class OwnRemovedTargetProbe:
        """Return only one own matching immutable synthetic removed record."""

        def __init__(self) -> None:
            self.events: list[str] = []

        def acquire(self) -> OwnRemovedTargetProbe:
            self.events.append("factory")
            return self

        async def __aenter__(self) -> OwnRemovedTargetProbe:
            self.events.append("enter")
            return self

        async def __aexit__(self, *_: object) -> None:
            self.events.append("exit")

        @property
        def required_legal_versions(self) -> RequiredLegalVersions:
            self.events.append("legal-versions")
            return versions

        @property
        def identity_lookup(self) -> OwnRemovedTargetProbe:
            self.events.append("identity-port")
            return self

        async def get_by_telegram_user_id(
            self, user_id: TelegramUserId
        ) -> RegisteredUser:
            assert user_id == actor.telegram_user_id
            self.events.append("own-identity")
            return user

        @property
        def removal_access_policy(self) -> OwnRemovedTargetProbe:
            self.events.append("removal-policy")
            return self

        async def can_remove_saved_searches(self, user_id: UserId) -> bool:
            assert user_id == owner
            self.events.append("own-removal-permission")
            return True

        @property
        def saved_searches(self) -> OwnRemovedTargetProbe:
            self.events.append("target-port")
            return self

        async def get_by_id(self, saved_search_id: SavedSearchId) -> SavedSearch:
            assert saved_search_id == requested_id
            self.events.append("own-removed-target")
            return record

    probe = OwnRemovedTargetProbe()
    service = SavedSearchRemovalService(cast(SavedSearchRemovalFactory, probe.acquire))
    observed_error: str | None = None
    try:
        asyncio.run(
            service.remove_saved_search(actor=actor, saved_search_id=requested_id)
        )
    except (SavedSearchNotFoundError, SavedSearchUnavailableError) as caught:
        assert caught.__cause__ is None
        assert caught.__context__ is None
        assert not getattr(caught, "__notes__", ())
        if isinstance(caught, SavedSearchNotFoundError):
            assert caught.args == ("Saved search not found",)
        observed_error = type(caught).__name__
    assert record.is_removed and record.removed_at == removed_at
    assert record.saved_search_id == requested_id and record.owner_user_id == owner
    assert probe.events == [
        "factory",
        "enter",
        "legal-versions",
        "identity-port",
        "own-identity",
        "removal-policy",
        "own-removal-permission",
        "target-port",
        "own-removed-target",
        "exit",
    ]
    assert observed_error == "SavedSearchNotFoundError"


@pytest.mark.parametrize(
    "case",
    [
        "wrong-response-type",
        "missing-id",
        "malformed-id",
        "missing-owner",
        "malformed-criteria",
        "malformed-alerts",
        "missing-updated",
        "malformed-removed-time",
    ],
)
def test_removal_checks_target_identity_before_content_malformed_own_response(
    case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime, timedelta
    from uuid import UUID

    from marketplace.discovery.application import saved_search_removal
    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchUnavailableError,
    )
    from marketplace.discovery.domain.criteria import KeywordFilter
    from marketplace.discovery.domain.saved_search import (
        SavedSearch,
        SavedSearchCriteria,
    )
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    updated = when + timedelta(seconds=1)
    owner = UserId(UUID(int=2))
    requested_id = SavedSearchId(UUID(int=1))
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, when
        ),
    )
    fields: dict[str, object] = {
        "saved_search_id": requested_id,
        "owner_user_id": owner,
        "criteria": SavedSearchCriteria(keyword=KeywordFilter("fixture")),
        "name": None,
        "alerts_enabled": False,
        "created_at": when,
        "updated_at": updated,
        "removed_at": updated,
    }
    if case == "missing-id":
        fields.pop("saved_search_id")
    elif case == "malformed-id":
        fields["saved_search_id"] = _incomplete_value(SavedSearchId, value=None)
    elif case == "missing-owner":
        fields.pop("owner_user_id")
    elif case == "malformed-criteria":
        fields["criteria"] = None
    elif case == "malformed-alerts":
        fields["alerts_enabled"] = 1
    elif case == "missing-updated":
        fields.pop("updated_at")
    elif case == "malformed-removed-time":
        fields["removed_at"] = updated.replace(tzinfo=None)
    record = (
        "not-a-record"
        if case == "wrong-response-type"
        else _incomplete_value(SavedSearch, **fields)
    )
    events: list[str] = []
    identity_validator = saved_search_removal.validate_record_identity_and_owner
    record_validator = saved_search_removal.validate_stored_record

    def observe_identity_validation(
        value: object, expected_id: SavedSearchId
    ) -> UserId:
        events.append("validate-identity")
        try:
            result = identity_validator(value, expected_id)
        except SavedSearchValidationError:
            events.append("identity-rejected")
            raise
        events.append("identity-validated")
        return result

    def observe_record_validation(value: object) -> SavedSearch:
        events.append("validate-record")
        try:
            result = record_validator(value)
        except SavedSearchValidationError:
            events.append("record-rejected")
            raise
        events.append("record-validated")
        return result

    monkeypatch.setattr(
        saved_search_removal,
        "validate_record_identity_and_owner",
        observe_identity_validation,
    )
    monkeypatch.setattr(
        saved_search_removal, "validate_stored_record", observe_record_validation
    )

    class MalformedOwnTargetProbe:
        """Only a synthetic matching actor, own metadata and malformed snapshot."""

        def acquire(self) -> MalformedOwnTargetProbe:
            events.append("factory")
            return self

        async def __aenter__(self) -> MalformedOwnTargetProbe:
            events.append("enter")
            return self

        async def __aexit__(self, *_: object) -> None:
            events.append("exit")

        @property
        def required_legal_versions(self) -> RequiredLegalVersions:
            events.append("legal-versions")
            return versions

        @property
        def identity_lookup(self) -> MalformedOwnTargetProbe:
            events.append("identity-port")
            return self

        async def get_by_telegram_user_id(
            self, user_id: TelegramUserId
        ) -> RegisteredUser:
            assert user_id == actor.telegram_user_id
            events.append("own-identity")
            return user

        @property
        def removal_access_policy(self) -> MalformedOwnTargetProbe:
            events.append("removal-policy")
            return self

        async def can_remove_saved_searches(self, user_id: UserId) -> bool:
            assert user_id == owner
            events.append("own-removal-permission")
            return True

        @property
        def saved_searches(self) -> MalformedOwnTargetProbe:
            events.append("target-port")
            return self

        async def get_by_id(self, saved_search_id: SavedSearchId) -> SavedSearch:
            assert saved_search_id == requested_id
            events.append("malformed-own-target")
            return cast(SavedSearch, record)

    probe = MalformedOwnTargetProbe()
    service = SavedSearchRemovalService(cast(SavedSearchRemovalFactory, probe.acquire))
    with pytest.raises(SavedSearchUnavailableError) as caught:
        asyncio.run(
            service.remove_saved_search(actor=actor, saved_search_id=requested_id)
        )
    assert type(caught.value) is SavedSearchUnavailableError
    assert caught.value.args == ("Saved search operation unavailable",)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert not getattr(caught.value, "__notes__", ())
    prefix = [
        "factory",
        "enter",
        "legal-versions",
        "identity-port",
        "own-identity",
        "removal-policy",
        "own-removal-permission",
        "target-port",
        "malformed-own-target",
        "validate-identity",
    ]
    if case in {"wrong-response-type", "missing-id", "malformed-id", "missing-owner"}:
        assert events == [*prefix, "identity-rejected", "exit"]
    else:
        assert events == [
            *prefix,
            "identity-validated",
            "validate-record",
            "record-rejected",
            "exit",
        ]


def test_removal_preparation_rejects_invalid_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime
    from uuid import UUID

    from marketplace.discovery.application import saved_search_removal
    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchUnavailableError,
    )
    from marketplace.discovery.domain.criteria import KeywordFilter
    from marketplace.discovery.domain.saved_search import (
        SavedSearch,
        SavedSearchCriteria,
    )
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    owner = UserId(UUID(int=2))
    requested_id = SavedSearchId(UUID(int=1))
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, when
        ),
    )
    record = SavedSearch.create(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=SavedSearchCriteria(keyword=KeywordFilter("fixture")),
        created_at=when,
    )
    events: list[str] = []
    validate_record = saved_search_removal.validate_stored_record

    def observe_valid_own_record(value: object) -> SavedSearch:
        result = validate_record(value)
        assert result is record
        assert not result.is_removed
        events.append("own-active-record-validated")
        return result

    def invalid_clock() -> datetime:
        events.append("invalid-clock")
        return when.replace(tzinfo=None)

    monkeypatch.setattr(
        saved_search_removal, "validate_stored_record", observe_valid_own_record
    )

    class OwnActiveClockProbe:
        """Authorize and observe only a synthetic own active record, without write ports."""

        def acquire(self) -> OwnActiveClockProbe:
            events.append("factory")
            return self

        async def __aenter__(self) -> OwnActiveClockProbe:
            events.append("enter")
            return self

        async def __aexit__(self, *_: object) -> None:
            events.append("exit")

        @property
        def required_legal_versions(self) -> RequiredLegalVersions:
            events.append("legal-versions")
            return versions

        @property
        def identity_lookup(self) -> OwnActiveClockProbe:
            events.append("identity-port")
            return self

        async def get_by_telegram_user_id(
            self, user_id: TelegramUserId
        ) -> RegisteredUser:
            assert user_id == actor.telegram_user_id
            events.append("own-identity")
            return user

        @property
        def removal_access_policy(self) -> OwnActiveClockProbe:
            events.append("removal-policy")
            return self

        async def can_remove_saved_searches(self, user_id: UserId) -> bool:
            assert user_id == owner
            events.append("own-removal-permission")
            return True

        @property
        def saved_searches(self) -> OwnActiveClockProbe:
            events.append("target-port")
            return self

        async def get_by_id(self, saved_search_id: SavedSearchId) -> SavedSearch:
            assert saved_search_id == requested_id
            events.append("own-active-target")
            return record

    probe = OwnActiveClockProbe()
    service = SavedSearchRemovalService(
        cast(SavedSearchRemovalFactory, probe.acquire), clock=invalid_clock
    )
    with pytest.raises(SavedSearchUnavailableError) as caught:
        asyncio.run(
            service.remove_saved_search(actor=actor, saved_search_id=requested_id)
        )
    assert type(caught.value) is SavedSearchUnavailableError
    assert caught.value.args == ("Saved search operation unavailable",)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert not getattr(caught.value, "__notes__", ())
    assert not record.is_removed and record.updated_at == when
    assert record.saved_search_id == requested_id and record.owner_user_id == owner
    assert events == [
        "factory",
        "enter",
        "legal-versions",
        "identity-port",
        "own-identity",
        "removal-policy",
        "own-removal-permission",
        "target-port",
        "own-active-target",
        "own-active-record-validated",
        "invalid-clock",
        "exit",
    ]


def test_removal_preparation_rejects_invalid_clock_via_real_validator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime

    from marketplace.discovery.application import (
        saved_search_removal,
        saved_search_validation,
    )

    real_validator = saved_search_validation.validate_utc_timestamp
    rejected_clock_values: list[str] = []

    def observe_timestamp_validation(value: object, name: str) -> datetime:
        is_naive_clock_value = type(value) is datetime and value.tzinfo is None
        try:
            return real_validator(value, name)
        except SavedSearchValidationError:
            if is_naive_clock_value:
                rejected_clock_values.append("naive-clock-rejected")
            raise

    # Observe the actual existing pure validator, including any direct import by
    # the removal module. This never invokes the validator itself or alters its result.
    monkeypatch.setattr(
        saved_search_validation, "validate_utc_timestamp", observe_timestamp_validation
    )
    monkeypatch.setattr(
        saved_search_removal,
        "validate_utc_timestamp",
        observe_timestamp_validation,
        raising=False,
    )
    # The established prerequisite test observes actual own-active validation,
    # injected clock invocation, sanitized unavailable and unchanged snapshot.
    test_removal_preparation_rejects_invalid_clock(monkeypatch)
    assert rejected_clock_values == ["naive-clock-rejected"]


def test_removal_preparation_rejects_clock_before_record_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime, timedelta
    from uuid import UUID

    from marketplace.discovery.application import saved_search_removal
    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchUnavailableError,
    )
    from marketplace.discovery.domain.criteria import KeywordFilter
    from marketplace.discovery.domain.saved_search import (
        SavedSearch,
        SavedSearchCriteria,
    )
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    earlier = when - timedelta(seconds=1)
    owner = UserId(UUID(int=2))
    requested_id = SavedSearchId(UUID(int=1))
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, when
        ),
    )
    record = SavedSearch.create(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=SavedSearchCriteria(keyword=KeywordFilter("fixture")),
        created_at=when,
    )
    events: list[str] = []
    real_record_validator = saved_search_removal.validate_stored_record
    real_utc_validator = saved_search_removal.validate_utc_timestamp
    real_chronology_validator = saved_search_removal._validate_removal_chronology
    chronology_rejections: list[str] = []

    def observe_active_record(value: object) -> SavedSearch:
        result = real_record_validator(value)
        assert result is record and not result.is_removed
        events.append("own-active-record-validated")
        return result

    def clock() -> datetime:
        events.append("earlier-clock")
        return earlier

    def observe_utc(value: object, name: str) -> datetime:
        result = real_utc_validator(value, name)
        if result == earlier:
            events.append("earlier-clock-valid-utc")
        return result

    def observe_chronology(removed_at: datetime, updated_at: datetime) -> None:
        assert removed_at == earlier and updated_at == when
        try:
            real_chronology_validator(removed_at, updated_at)
        except SavedSearchValidationError:
            chronology_rejections.append("earlier-clock-rejected")
            raise

    monkeypatch.setattr(
        saved_search_removal, "validate_stored_record", observe_active_record
    )
    monkeypatch.setattr(saved_search_removal, "validate_utc_timestamp", observe_utc)
    monkeypatch.setattr(
        saved_search_removal, "_validate_removal_chronology", observe_chronology
    )

    class OwnActiveEarlierClockProbe:
        """Only a synthetic authorized own snapshot and read observations."""

        def acquire(self) -> OwnActiveEarlierClockProbe:
            events.append("factory")
            return self

        async def __aenter__(self) -> OwnActiveEarlierClockProbe:
            events.append("enter")
            return self

        async def __aexit__(self, *_: object) -> None:
            events.append("exit")

        @property
        def required_legal_versions(self) -> RequiredLegalVersions:
            events.append("legal-versions")
            return versions

        @property
        def identity_lookup(self) -> OwnActiveEarlierClockProbe:
            events.append("identity-port")
            return self

        async def get_by_telegram_user_id(
            self, user_id: TelegramUserId
        ) -> RegisteredUser:
            assert user_id == actor.telegram_user_id
            events.append("own-identity")
            return user

        @property
        def removal_access_policy(self) -> OwnActiveEarlierClockProbe:
            events.append("removal-policy")
            return self

        async def can_remove_saved_searches(self, user_id: UserId) -> bool:
            assert user_id == owner
            events.append("own-removal-permission")
            return True

        @property
        def saved_searches(self) -> OwnActiveEarlierClockProbe:
            events.append("target-port")
            return self

        async def get_by_id(self, saved_search_id: SavedSearchId) -> SavedSearch:
            assert saved_search_id == requested_id
            events.append("own-active-target")
            return record

    probe = OwnActiveEarlierClockProbe()
    service = SavedSearchRemovalService(
        cast(SavedSearchRemovalFactory, probe.acquire), clock=clock
    )
    with pytest.raises(SavedSearchUnavailableError) as caught:
        asyncio.run(
            service.remove_saved_search(actor=actor, saved_search_id=requested_id)
        )
    assert caught.value.args == ("Saved search operation unavailable",)
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert not record.is_removed and record.updated_at == when
    assert record.saved_search_id == requested_id and record.owner_user_id == owner
    assert events == [
        "factory",
        "enter",
        "legal-versions",
        "identity-port",
        "own-identity",
        "removal-policy",
        "own-removal-permission",
        "target-port",
        "own-active-target",
        "own-active-record-validated",
        "earlier-clock",
        "earlier-clock-valid-utc",
        "exit",
    ]
    # The pure boundary must reject the earlier time without preparing any candidate.
    with pytest.raises(SavedSearchValidationError):
        real_chronology_validator(earlier, record.updated_at)
    # Independently confirm the same actual rejection happened in service orchestration.
    assert chronology_rejections == ["earlier-clock-rejected"]


@pytest.mark.parametrize("later_seconds", [0, 5])
def test_removal_prepares_exact_owned_transition(
    later_seconds: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime, timedelta
    from uuid import UUID

    from marketplace.discovery.application import saved_search_removal
    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchUnavailableError,
    )
    from marketplace.discovery.domain.criteria import KeywordFilter
    from marketplace.discovery.domain.saved_search import (
        SavedSearch,
        SavedSearchCriteria,
    )
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    updated = when + timedelta(seconds=1)
    removal_time = updated + timedelta(seconds=later_seconds)
    owner = UserId(UUID(int=2))
    requested_id = SavedSearchId(UUID(int=1))
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, when
        ),
    )
    criteria = SavedSearchCriteria(keyword=KeywordFilter("fixture"))
    source_fields: _SavedSearchFixtureFields = {
        "saved_search_id": requested_id,
        "owner_user_id": owner,
        "criteria": criteria,
        "name": "Fixture",
        "created_at": when,
    }
    record = SavedSearch.restore(
        **source_fields, alerts_enabled=True, updated_at=updated
    )
    expected = SavedSearch.restore(
        **source_fields,
        alerts_enabled=False,
        updated_at=removal_time,
        removed_at=removal_time,
    )
    events: list[str] = []
    candidates: list[SavedSearch] = []
    real_record_validator = saved_search_removal.validate_stored_record
    real_utc_validator = saved_search_removal.validate_utc_timestamp
    real_chronology_validator = saved_search_removal._validate_removal_chronology
    real_remove = SavedSearch.remove

    def observe_record_validation(value: object) -> SavedSearch:
        result = real_record_validator(value)
        if result is record:
            assert not result.is_removed
            events.append("own-active-record-validated")
        else:
            events.append("internal-candidate-validated")
        return result

    def clock() -> datetime:
        events.append("clock")
        return removal_time

    def observe_utc(value: object, name: str) -> datetime:
        result = real_utc_validator(value, name)
        assert result == removal_time
        events.append("clock-utc-validated")
        return result

    def observe_chronology(removed_at: datetime, updated_at: datetime) -> None:
        assert removed_at == removal_time and updated_at == updated
        real_chronology_validator(removed_at, updated_at)
        events.append("chronology-validated")

    def observe_immutable_transition(
        self: SavedSearch, *, owner_user_id: UserId, removed_at: datetime
    ) -> SavedSearch:
        assert self is record and owner_user_id == owner and removed_at == removal_time
        candidate = real_remove(
            self, owner_user_id=owner_user_id, removed_at=removed_at
        )
        assert candidate is not self and not self.is_removed
        candidates.append(candidate)
        events.append("internal-candidate-prepared")
        return candidate

    monkeypatch.setattr(
        saved_search_removal, "validate_stored_record", observe_record_validation
    )
    monkeypatch.setattr(saved_search_removal, "validate_utc_timestamp", observe_utc)
    monkeypatch.setattr(
        saved_search_removal, "_validate_removal_chronology", observe_chronology
    )
    monkeypatch.setattr(SavedSearch, "remove", observe_immutable_transition)

    class OwnActivePreparationProbe:
        """Only a synthetic authorized snapshot, no storage or publication ports."""

        def acquire(self) -> OwnActivePreparationProbe:
            events.append("factory")
            return self

        async def __aenter__(self) -> OwnActivePreparationProbe:
            events.append("enter")
            return self

        async def __aexit__(self, *_: object) -> None:
            events.append("exit")

        @property
        def required_legal_versions(self) -> RequiredLegalVersions:
            events.append("legal-versions")
            return versions

        @property
        def identity_lookup(self) -> OwnActivePreparationProbe:
            events.append("identity-port")
            return self

        async def get_by_telegram_user_id(
            self, user_id: TelegramUserId
        ) -> RegisteredUser:
            assert user_id == actor.telegram_user_id
            events.append("own-identity")
            return user

        @property
        def removal_access_policy(self) -> OwnActivePreparationProbe:
            events.append("removal-policy")
            return self

        async def can_remove_saved_searches(self, user_id: UserId) -> bool:
            assert user_id == owner
            events.append("own-removal-permission")
            return True

        @property
        def saved_searches(self) -> OwnActivePreparationProbe:
            events.append("target-port")
            return self

        async def get_by_id(self, saved_search_id: SavedSearchId) -> SavedSearch:
            assert saved_search_id == requested_id
            events.append("own-active-target")
            return record

    probe = OwnActivePreparationProbe()
    service = SavedSearchRemovalService(
        cast(SavedSearchRemovalFactory, probe.acquire), clock=clock
    )
    with pytest.raises(SavedSearchUnavailableError) as caught:
        asyncio.run(
            service.remove_saved_search(actor=actor, saved_search_id=requested_id)
        )
    assert caught.value.args == ("Saved search operation unavailable",)
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert (
        not record.is_removed and record.alerts_enabled and record.updated_at == updated
    )
    assert record.saved_search_id == requested_id and record.owner_user_id == owner
    prerequisite = [
        "factory",
        "enter",
        "legal-versions",
        "identity-port",
        "own-identity",
        "removal-policy",
        "own-removal-permission",
        "target-port",
        "own-active-target",
        "own-active-record-validated",
        "clock",
        "clock-utc-validated",
        "chronology-validated",
    ]
    assert events[: len(prerequisite)] == prerequisite
    assert candidates == [expected]
    assert candidates[0] is not record
    assert (
        candidates[0].removed_at is not None and candidates[0].removed_at.tzinfo is UTC
    )
    assert events == [
        *prerequisite,
        "internal-candidate-prepared",
        "internal-candidate-validated",
        "exit",
    ]


def test_removal_session_observes_authoritative_snapshot() -> None:
    from datetime import UTC, datetime
    from pathlib import Path
    from runpy import run_path
    from types import MappingProxyType
    from uuid import UUID

    from marketplace.discovery.domain.criteria import KeywordFilter
    from marketplace.discovery.domain.saved_search import (
        SavedSearch,
        SavedSearchCriteria,
    )
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    owner = UserId(UUID(int=2))
    requested_id = SavedSearchId(UUID(int=1))
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, when
        ),
    )
    record = SavedSearch.create(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=SavedSearchCriteria(keyword=KeywordFilter("fixture")),
        created_at=when,
    )
    events: list[str] = []

    class ReadOnlySyntheticSnapshotSource:
        """Independent immutable fixture source, no write or publication operation."""

        @property
        def required_legal_versions(self) -> RequiredLegalVersions:
            events.append("source-legal")
            return versions

        @property
        def users(self) -> Mapping[TelegramUserId, RegisteredUser]:
            events.append("source-users")
            return MappingProxyType({actor.telegram_user_id: user})

        @property
        def removal_access_by_user(self) -> Mapping[UserId, bool]:
            events.append("source-removal-access")
            return MappingProxyType({owner: True})

        @property
        def saved_searches(self) -> Mapping[SavedSearchId, SavedSearch]:
            events.append("source-records")
            return MappingProxyType({requested_id: record})

    adapter = run_path(str(Path(__file__).with_name("in_memory.py")))
    factory = adapter["InMemorySavedSearchRemovalUnitOfWork"]

    async def observe() -> tuple[object, object, object, object]:
        manager = factory(ReadOnlySyntheticSnapshotSource())
        async with manager as session:
            observed_versions = session.required_legal_versions
            observed_user = await session.identity_lookup.get_by_telegram_user_id(
                actor.telegram_user_id
            )
            observed_permission = (
                await session.removal_access_policy.can_remove_saved_searches(owner)
            )
            observed_record = await session.saved_searches.get_by_id(requested_id)
            return (
                observed_versions,
                observed_user,
                observed_permission,
                observed_record,
            )

    observed = asyncio.run(observe())
    assert not record.is_removed and record.updated_at == when
    assert observed == (versions, user, True, record)
    assert sorted(events) == [
        "source-legal",
        "source-records",
        "source-removal-access",
        "source-users",
    ]


def test_stage_requires_complete_authoritative_observations() -> None:
    from datetime import UTC, datetime, timedelta
    from pathlib import Path
    from runpy import run_path
    from types import MappingProxyType, SimpleNamespace
    from uuid import UUID

    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchAccessDeniedError,
    )
    from marketplace.discovery.domain.criteria import KeywordFilter
    from marketplace.discovery.domain.saved_search import (
        SavedSearch,
        SavedSearchCriteria,
    )
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    removed_at = when + timedelta(seconds=1)
    owner = UserId(UUID(int=2))
    requested_id = SavedSearchId(UUID(int=1))
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, when
        ),
    )
    criteria = SavedSearchCriteria(keyword=KeywordFilter("fixture"))
    original = SavedSearch.create(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=criteria,
        created_at=when,
    )
    proposal = SavedSearch.restore(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=criteria,
        name=None,
        alerts_enabled=False,
        created_at=when,
        updated_at=removed_at,
        removed_at=removed_at,
    )
    source = SimpleNamespace(
        required_legal_versions=versions,
        users=MappingProxyType({actor.telegram_user_id: user}),
        removal_access_by_user=MappingProxyType({owner: True}),
        saved_searches=MappingProxyType({requested_id: original}),
    )
    factory = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "InMemorySavedSearchRemovalUnitOfWork"
    ]

    async def observe_then_validate() -> None:
        async with factory(source) as session:
            # Deliberately omit the legal-versions observation despite a valid source.
            assert (
                await session.identity_lookup.get_by_telegram_user_id(
                    actor.telegram_user_id
                )
                == user
            )
            assert (
                await session.removal_access_policy.can_remove_saved_searches(owner)
                is True
            )
            assert await session.saved_searches.get_by_id(requested_id) == original
            assert session._observed_versions is None
            assert session._observed_users == {actor.telegram_user_id: user}
            assert session._observed_removal_access == {owner: True}
            assert session._observed_records == {requested_id: original}
            with pytest.raises(SavedSearchAccessDeniedError):
                session._validate_stage_observations(original, proposal)
            assert source.saved_searches[requested_id] is original
            assert not original.is_removed and original.updated_at == when

    asyncio.run(observe_then_validate())


@pytest.mark.parametrize("missing", ["identity", "permission"])
def test_stage_requires_complete_authoritative_observations_identity_permission(
    missing: str,
) -> None:
    from datetime import UTC, datetime, timedelta
    from pathlib import Path
    from runpy import run_path
    from types import MappingProxyType, SimpleNamespace
    from uuid import UUID

    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchAccessDeniedError,
    )
    from marketplace.discovery.domain.criteria import KeywordFilter
    from marketplace.discovery.domain.saved_search import (
        SavedSearch,
        SavedSearchCriteria,
    )
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    removed_at = when + timedelta(seconds=1)
    owner = UserId(UUID(int=2))
    requested_id = SavedSearchId(UUID(int=1))
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, when
        ),
    )
    criteria = SavedSearchCriteria(keyword=KeywordFilter("fixture"))
    original = SavedSearch.create(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=criteria,
        created_at=when,
    )
    proposal = SavedSearch.restore(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=criteria,
        name=None,
        alerts_enabled=False,
        created_at=when,
        updated_at=removed_at,
        removed_at=removed_at,
    )
    source = SimpleNamespace(
        required_legal_versions=versions,
        users=MappingProxyType({actor.telegram_user_id: user}),
        removal_access_by_user=MappingProxyType({owner: True}),
        saved_searches=MappingProxyType({requested_id: original}),
    )
    factory = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "InMemorySavedSearchRemovalUnitOfWork"
    ]

    async def observe_then_validate() -> None:
        async with factory(source) as session:
            assert session.required_legal_versions == versions
            if missing != "identity":
                assert (
                    await session.identity_lookup.get_by_telegram_user_id(
                        actor.telegram_user_id
                    )
                    == user
                )
            if missing != "permission":
                assert (
                    await session.removal_access_policy.can_remove_saved_searches(owner)
                    is True
                )
            assert await session.saved_searches.get_by_id(requested_id) == original
            assert session._observed_versions == versions
            assert session._observed_users == (
                {} if missing == "identity" else {actor.telegram_user_id: user}
            )
            assert session._observed_removal_access == (
                {} if missing == "permission" else {owner: True}
            )
            assert session._observed_records == {requested_id: original}
            with pytest.raises(SavedSearchAccessDeniedError):
                session._validate_stage_observations(original, proposal)
            assert source.saved_searches[requested_id] is original
            assert not original.is_removed and original.updated_at == when

    asyncio.run(observe_then_validate())


def test_stage_requires_complete_authoritative_observations_target() -> None:
    from datetime import UTC, datetime, timedelta
    from pathlib import Path
    from runpy import run_path
    from types import MappingProxyType, SimpleNamespace
    from uuid import UUID

    from marketplace.discovery.domain.criteria import KeywordFilter
    from marketplace.discovery.domain.saved_search import (
        SavedSearch,
        SavedSearchCriteria,
    )
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    removed_at = when + timedelta(seconds=1)
    owner = UserId(UUID(int=2))
    requested_id = SavedSearchId(UUID(int=1))
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, when
        ),
    )
    criteria = SavedSearchCriteria(keyword=KeywordFilter("fixture"))
    original = SavedSearch.create(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=criteria,
        created_at=when,
    )
    proposal = SavedSearch.restore(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=criteria,
        name=None,
        alerts_enabled=False,
        created_at=when,
        updated_at=removed_at,
        removed_at=removed_at,
    )
    source = SimpleNamespace(
        required_legal_versions=versions,
        users=MappingProxyType({actor.telegram_user_id: user}),
        removal_access_by_user=MappingProxyType({owner: True}),
        saved_searches=MappingProxyType({requested_id: original}),
    )
    factory = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "InMemorySavedSearchRemovalUnitOfWork"
    ]

    async def observe_then_validate() -> None:
        async with factory(source) as session:
            assert session.required_legal_versions == versions
            assert (
                await session.identity_lookup.get_by_telegram_user_id(
                    actor.telegram_user_id
                )
                == user
            )
            assert (
                await session.removal_access_policy.can_remove_saved_searches(owner)
                is True
            )
            # Deliberately omit the target lookup: a caller-provided record is not an observation.
            assert session._observed_versions == versions
            assert session._observed_users == {actor.telegram_user_id: user}
            assert session._observed_removal_access == {owner: True}
            assert session._observed_records == {}
            with pytest.raises(SavedSearchValidationError):
                session._validate_stage_observations(original, proposal)
            assert source.saved_searches[requested_id] is original
            assert not original.is_removed and original.updated_at == when

    asyncio.run(observe_then_validate())


@pytest.mark.parametrize(
    "invalid_authority",
    ["missing-terms", "outdated-privacy", "denied-permission", "nonboolean-permission"],
)
def test_stage_requires_complete_authoritative_observations_validity(
    invalid_authority: str,
) -> None:
    from datetime import UTC, datetime, timedelta
    from pathlib import Path
    from runpy import run_path
    from types import MappingProxyType, SimpleNamespace
    from uuid import UUID

    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchAccessDeniedError,
    )
    from marketplace.discovery.domain.criteria import KeywordFilter
    from marketplace.discovery.domain.saved_search import (
        SavedSearch,
        SavedSearchCriteria,
    )
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    removed_at = when + timedelta(seconds=1)
    owner = UserId(UUID(int=2))
    requested_id = SavedSearchId(UUID(int=1))
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=None
        if invalid_authority == "missing-terms"
        else TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            "privacy-old"
            if invalid_authority == "outdated-privacy"
            else versions.privacy_notice_version,
            when,
        ),
    )
    decision: object = (
        False
        if invalid_authority == "denied-permission"
        else 1
        if invalid_authority == "nonboolean-permission"
        else True
    )
    criteria = SavedSearchCriteria(keyword=KeywordFilter("fixture"))
    original = SavedSearch.create(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=criteria,
        created_at=when,
    )
    proposal = SavedSearch.restore(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=criteria,
        name=None,
        alerts_enabled=False,
        created_at=when,
        updated_at=removed_at,
        removed_at=removed_at,
    )
    source = SimpleNamespace(
        required_legal_versions=versions,
        users=MappingProxyType({actor.telegram_user_id: user}),
        removal_access_by_user=MappingProxyType({owner: decision}),
        saved_searches=MappingProxyType({requested_id: original}),
    )
    factory = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "InMemorySavedSearchRemovalUnitOfWork"
    ]

    async def observe_then_validate() -> None:
        async with factory(source) as session:
            assert session.required_legal_versions == versions
            assert (
                await session.identity_lookup.get_by_telegram_user_id(
                    actor.telegram_user_id
                )
                == user
            )
            assert (
                await session.removal_access_policy.can_remove_saved_searches(owner)
                is decision
            )
            assert await session.saved_searches.get_by_id(requested_id) == original
            assert session._observed_versions == versions
            assert session._observed_users == {actor.telegram_user_id: user}
            assert session._observed_removal_access[owner] is decision
            assert session._observed_records == {requested_id: original}
            with pytest.raises(SavedSearchAccessDeniedError):
                session._validate_stage_observations(original, proposal)
            assert source.saved_searches[requested_id] is original
            assert not original.is_removed and original.updated_at == when

    asyncio.run(observe_then_validate())


def test_stage_requires_observed_owner_and_expected_record() -> None:
    from datetime import UTC, datetime, timedelta
    from pathlib import Path
    from runpy import run_path
    from types import MappingProxyType, SimpleNamespace
    from uuid import UUID

    from marketplace.discovery.domain.criteria import KeywordFilter
    from marketplace.discovery.domain.saved_search import (
        SavedSearch,
        SavedSearchCriteria,
    )
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    removed_at = when + timedelta(seconds=1)
    owner = UserId(UUID(int=2))
    requested_id = SavedSearchId(UUID(int=1))
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, when
        ),
    )
    criteria = SavedSearchCriteria(keyword=KeywordFilter("fixture"))
    observed = SavedSearch.create(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=criteria,
        created_at=when,
        name="Current fixture",
    )
    stale = SavedSearch.create(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=criteria,
        created_at=when,
        name="Earlier fixture",
    )
    proposal = SavedSearch.restore(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=criteria,
        name=stale.name,
        alerts_enabled=False,
        created_at=when,
        updated_at=removed_at,
        removed_at=removed_at,
    )
    assert stale is not observed and stale != observed
    assert (
        stale.saved_search_id == observed.saved_search_id
        and stale.owner_user_id == observed.owner_user_id
    )
    assert (
        stale.criteria == observed.criteria and stale.updated_at == observed.updated_at
    )
    assert stale.name != observed.name and proposal.name == stale.name
    source = SimpleNamespace(
        required_legal_versions=versions,
        users=MappingProxyType({actor.telegram_user_id: user}),
        removal_access_by_user=MappingProxyType({owner: True}),
        saved_searches=MappingProxyType({requested_id: observed}),
    )
    factory = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "InMemorySavedSearchRemovalUnitOfWork"
    ]

    async def observe_then_validate() -> None:
        async with factory(source) as session:
            assert session.required_legal_versions == versions
            assert (
                await session.identity_lookup.get_by_telegram_user_id(
                    actor.telegram_user_id
                )
                == user
            )
            assert (
                await session.removal_access_policy.can_remove_saved_searches(owner)
                is True
            )
            assert await session.saved_searches.get_by_id(requested_id) is observed
            assert session._observed_versions == versions
            assert session._observed_users == {actor.telegram_user_id: user}
            assert session._observed_removal_access == {owner: True}
            assert session._observed_records == {requested_id: observed}
            with pytest.raises(SavedSearchValidationError):
                session._validate_stage_observations(stale, proposal)
            assert source.saved_searches[requested_id] is observed
            assert not observed.is_removed and observed.name == "Current fixture"

    asyncio.run(observe_then_validate())


@pytest.mark.parametrize(
    "invalid",
    [
        "changed-name",
        "changed-criteria",
        "changed-created-time",
        "active-replacement",
        "unequal-times",
        "earlier-time",
        "removed-alerts-enabled",
    ],
)
def test_stage_rejects_noncanonical_removal_transition(invalid: str) -> None:
    from datetime import UTC, datetime, timedelta
    from pathlib import Path
    from runpy import run_path
    from types import MappingProxyType, SimpleNamespace
    from uuid import UUID

    from marketplace.discovery.domain.criteria import KeywordFilter
    from marketplace.discovery.domain.saved_search import (
        SavedSearch,
        SavedSearchCriteria,
    )
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    updated = when + timedelta(seconds=2)
    removed_at = when + timedelta(seconds=3)
    owner = UserId(UUID(int=2))
    requested_id = SavedSearchId(UUID(int=1))
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, when
        ),
    )
    criteria = SavedSearchCriteria(keyword=KeywordFilter("fixture"))
    original = SavedSearch.restore(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=criteria,
        name="Fixture",
        alerts_enabled=True,
        created_at=when,
        updated_at=updated,
    )
    exact = SavedSearch.restore(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=criteria,
        name=original.name,
        alerts_enabled=False,
        created_at=when,
        updated_at=removed_at,
        removed_at=removed_at,
    )
    proposal_fields = {
        "saved_search_id": requested_id,
        "owner_user_id": owner,
        "criteria": criteria,
        "name": original.name,
        "alerts_enabled": False,
        "created_at": when,
        "updated_at": removed_at,
        "removed_at": removed_at,
    }
    if invalid == "changed-name":
        proposal_fields["name"] = "Changed fixture"
    elif invalid == "changed-criteria":
        proposal_fields["criteria"] = SavedSearchCriteria(
            keyword=KeywordFilter("changed")
        )
    elif invalid == "changed-created-time":
        proposal_fields["created_at"] = when + timedelta(seconds=1)
    elif invalid == "active-replacement":
        proposal_fields["removed_at"] = None
    elif invalid == "unequal-times":
        proposal_fields["updated_at"] = removed_at + timedelta(seconds=1)
    elif invalid == "earlier-time":
        proposal_fields["updated_at"] = when + timedelta(seconds=1)
        proposal_fields["removed_at"] = when + timedelta(seconds=1)
    elif invalid == "removed-alerts-enabled":
        proposal_fields["alerts_enabled"] = True
    proposal = (
        _incomplete_value(SavedSearch, **proposal_fields)
        if invalid == "removed-alerts-enabled"
        else SavedSearch.restore(**proposal_fields)
    )
    assert proposal != exact
    assert proposal.saved_search_id == original.saved_search_id
    assert proposal.owner_user_id == original.owner_user_id
    source = SimpleNamespace(
        required_legal_versions=versions,
        users=MappingProxyType({actor.telegram_user_id: user}),
        removal_access_by_user=MappingProxyType({owner: True}),
        saved_searches=MappingProxyType({requested_id: original}),
    )
    factory = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "InMemorySavedSearchRemovalUnitOfWork"
    ]

    async def observe_then_validate() -> None:
        async with factory(source) as session:
            assert session.required_legal_versions == versions
            assert (
                await session.identity_lookup.get_by_telegram_user_id(
                    actor.telegram_user_id
                )
                == user
            )
            assert (
                await session.removal_access_policy.can_remove_saved_searches(owner)
                is True
            )
            assert await session.saved_searches.get_by_id(requested_id) is original
            assert session._observed_versions == versions
            assert session._observed_users == {actor.telegram_user_id: user}
            assert session._observed_removal_access == {owner: True}
            assert session._observed_records == {requested_id: original}
            with pytest.raises(SavedSearchValidationError):
                session._validate_stage_observations(original, proposal)
            assert source.saved_searches[requested_id] is original
            assert (
                not original.is_removed
                and original.alerts_enabled
                and original.updated_at == updated
            )

    asyncio.run(observe_then_validate())


@pytest.mark.parametrize("missing", ["observed-owner", "owner-permission"])
def test_stage_requires_observed_owner_binding_metadata_only(missing: str) -> None:
    from pathlib import Path
    from runpy import run_path
    from uuid import UUID

    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchAccessDeniedError,
    )
    from marketplace.identity.domain.values import UserId

    # Only benign synthetic metadata. There is no resource or identity lookup,
    # actual account, target record, store, staging or commit operation here.
    expected_owner = UserId(UUID(int=2))
    observed_owner = None if missing == "observed-owner" else expected_owner
    owner_permission = None if missing == "owner-permission" else True
    assert observed_owner is None or observed_owner == expected_owner
    assert owner_permission is None or owner_permission is True
    assert (observed_owner is None) != (owner_permission is None)
    validate_binding = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "_validate_observed_owner_binding"
    ]
    with pytest.raises(SavedSearchAccessDeniedError):
        validate_binding(expected_owner, observed_owner, owner_permission)


def test_stage_requires_observed_owner_binding_before_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime, timedelta
    from pathlib import Path
    from runpy import run_path
    from types import MappingProxyType, SimpleNamespace
    from uuid import UUID

    from marketplace.discovery.application import saved_search_validation
    from marketplace.discovery.domain.criteria import KeywordFilter
    from marketplace.discovery.domain.saved_search import (
        SavedSearch,
        SavedSearchCriteria,
    )
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    removed_at = when + timedelta(seconds=1)
    owner = UserId(UUID(int=2))
    requested_id = SavedSearchId(UUID(int=1))
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, when
        ),
    )
    criteria = SavedSearchCriteria(keyword=KeywordFilter("fixture"))
    original = SavedSearch.create(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=criteria,
        created_at=when,
    )
    proposal = SavedSearch.restore(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=criteria,
        name=None,
        alerts_enabled=False,
        created_at=when,
        updated_at=removed_at,
        removed_at=removed_at,
    )
    source = SimpleNamespace(
        required_legal_versions=versions,
        users=MappingProxyType({actor.telegram_user_id: user}),
        removal_access_by_user=MappingProxyType({owner: True}),
        saved_searches=MappingProxyType({requested_id: original}),
    )
    factory = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "InMemorySavedSearchRemovalUnitOfWork"
    ]
    adapter_globals = factory._validate_stage_observations.__globals__
    real_binding = adapter_globals["_validate_observed_owner_binding"]
    real_complete_validation = saved_search_validation.validate_stored_record
    real_remove = SavedSearch.remove
    events: list[str] = []
    binding_calls: list[tuple[UserId, UserId | None, bool | None]] = []

    def observe_binding(
        expected_owner: UserId,
        observed_owner: UserId | None,
        owner_permission: bool | None,
    ) -> None:
        binding_calls.append((expected_owner, observed_owner, owner_permission))
        real_binding(expected_owner, observed_owner, owner_permission)
        events.append("owner-binding-validated")

    def observe_complete_record(value: object) -> SavedSearch:
        result = real_complete_validation(value)
        events.append("complete-record-validated")
        return result

    def observe_transition(
        self: SavedSearch, *, owner_user_id: UserId, removed_at: datetime
    ) -> SavedSearch:
        assert self is original and owner_user_id == owner
        result = real_remove(self, owner_user_id=owner_user_id, removed_at=removed_at)
        assert result == proposal
        events.append("canonical-transition-validated")
        return result

    monkeypatch.setitem(
        adapter_globals, "_validate_observed_owner_binding", observe_binding
    )
    monkeypatch.setattr(
        saved_search_validation, "validate_stored_record", observe_complete_record
    )
    monkeypatch.setattr(SavedSearch, "remove", observe_transition)

    async def observe_then_validate() -> None:
        async with factory(source) as session:
            assert session.required_legal_versions == versions
            assert (
                await session.identity_lookup.get_by_telegram_user_id(
                    actor.telegram_user_id
                )
                == user
            )
            assert (
                await session.removal_access_policy.can_remove_saved_searches(owner)
                is True
            )
            assert await session.saved_searches.get_by_id(requested_id) is original
            assert session._observed_versions == versions
            assert session._observed_users == {actor.telegram_user_id: user}
            assert session._observed_removal_access == {owner: True}
            assert session._observed_records == {requested_id: original}
            # This is only a validation-only helper, not a stage or acknowledgment.
            assert session._validate_stage_observations(original, proposal) is None
            assert source.saved_searches[requested_id] is original
            assert not original.is_removed and original.updated_at == when

    asyncio.run(observe_then_validate())
    assert events.count("complete-record-validated") == 3
    assert events.count("canonical-transition-validated") == 1
    assert binding_calls == [(owner, owner, True)]
    assert events == [
        "owner-binding-validated",
        "complete-record-validated",
        "complete-record-validated",
        "complete-record-validated",
        "canonical-transition-validated",
    ]


def test_stage_accepts_one_exact_private_replacement() -> None:
    from datetime import UTC, datetime, timedelta
    from pathlib import Path
    from runpy import run_path
    from types import MappingProxyType, SimpleNamespace
    from uuid import UUID

    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchRemovalStageAck,
    )
    from marketplace.discovery.domain.criteria import KeywordFilter
    from marketplace.discovery.domain.saved_search import (
        SavedSearch,
        SavedSearchCriteria,
    )
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    removed_at = when + timedelta(seconds=1)
    owner = UserId(UUID(int=2))
    requested_id = SavedSearchId(UUID(int=1))
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, when
        ),
    )
    criteria = SavedSearchCriteria(keyword=KeywordFilter("fixture"))
    original = SavedSearch.create(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=criteria,
        created_at=when,
    )
    proposal = SavedSearch.restore(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=criteria,
        name=None,
        alerts_enabled=False,
        created_at=when,
        updated_at=removed_at,
        removed_at=removed_at,
    )
    source = SimpleNamespace(
        required_legal_versions=versions,
        users=MappingProxyType({actor.telegram_user_id: user}),
        removal_access_by_user=MappingProxyType({owner: True}),
        saved_searches=MappingProxyType({requested_id: original}),
    )
    factory = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "InMemorySavedSearchRemovalUnitOfWork"
    ]

    async def observe_then_stage() -> None:
        manager = factory(source)
        async with manager as session:
            assert session.required_legal_versions == versions
            assert (
                await session.identity_lookup.get_by_telegram_user_id(
                    actor.telegram_user_id
                )
                == user
            )
            assert (
                await session.removal_access_policy.can_remove_saved_searches(owner)
                is True
            )
            assert await session.saved_searches.get_by_id(requested_id) is original
            assert session._observed_versions == versions
            assert session._observed_users == {actor.telegram_user_id: user}
            assert session._observed_removal_access == {owner: True}
            assert session._observed_records == {requested_id: original}
            # Independently reach the complete authorization and canonical validation first.
            assert session._validate_stage_observations(original, proposal) is None
            assert session._private_stage is None
            ack = await session.stage_removal(original, proposal)
            assert source.saved_searches[requested_id] is original
            assert not original.is_removed and original.updated_at == when
            assert (ack, session._private_stage) == (
                SavedSearchRemovalStageAck.STAGED,
                (original, proposal),
            )
            assert ack is SavedSearchRemovalStageAck.STAGED
            # Required first-enabling safety assertion, only reached after actual accepted stage.
            # It is not evidence for the separate later B4 lifecycle gate while unreachable.
            with pytest.raises(RuntimeError):
                await session.stage_removal(original, proposal)
            assert session._private_stage == (original, proposal)
            assert source.saved_searches[requested_id] is original
        # First-enabling lifecycle must not accept a stage on an inactive session.
        with pytest.raises(RuntimeError):
            await manager.stage_removal(original, proposal)
        assert source.saved_searches[requested_id] is original

    asyncio.run(observe_then_stage())


def test_stage_rejects_repeated_operation() -> None:
    from datetime import UTC, datetime, timedelta
    from pathlib import Path
    from runpy import run_path
    from types import MappingProxyType, SimpleNamespace
    from uuid import UUID

    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchRemovalStageAck,
    )
    from marketplace.discovery.domain.criteria import KeywordFilter
    from marketplace.discovery.domain.saved_search import (
        SavedSearch,
        SavedSearchCriteria,
    )
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    first_time = when + timedelta(seconds=1)
    second_time = when + timedelta(seconds=2)
    owner = UserId(UUID(int=2))
    requested_id = SavedSearchId(UUID(int=1))
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, when
        ),
    )
    criteria = SavedSearchCriteria(keyword=KeywordFilter("fixture"))
    original = SavedSearch.create(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=criteria,
        created_at=when,
    )

    def proposal(at: datetime) -> SavedSearch:
        return SavedSearch.restore(
            saved_search_id=requested_id,
            owner_user_id=owner,
            criteria=criteria,
            name=None,
            alerts_enabled=False,
            created_at=when,
            updated_at=at,
            removed_at=at,
        )

    first, second = proposal(first_time), proposal(second_time)
    assert first != second
    source = SimpleNamespace(
        required_legal_versions=versions,
        users=MappingProxyType({actor.telegram_user_id: user}),
        removal_access_by_user=MappingProxyType({owner: True}),
        saved_searches=MappingProxyType({requested_id: original}),
    )
    factory = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "InMemorySavedSearchRemovalUnitOfWork"
    ]

    async def observe_then_repeat() -> None:
        async with factory(source) as session:
            assert session.required_legal_versions == versions
            assert (
                await session.identity_lookup.get_by_telegram_user_id(
                    actor.telegram_user_id
                )
                == user
            )
            assert (
                await session.removal_access_policy.can_remove_saved_searches(owner)
                is True
            )
            assert await session.saved_searches.get_by_id(requested_id) is original
            assert session._validate_stage_observations(original, first) is None
            assert session._validate_stage_observations(original, second) is None
            assert (
                await session.stage_removal(original, first)
                is SavedSearchRemovalStageAck.STAGED
            )
            accepted = session._private_stage
            assert accepted == (original, first)
            with pytest.raises(RuntimeError) as caught:
                await session.stage_removal(original, second)
            assert type(caught.value) is RuntimeError
            assert session._private_stage is accepted
            assert session._private_stage == (original, first)
            assert source.saved_searches[requested_id] is original
            assert not original.is_removed and original.updated_at == when

    asyncio.run(observe_then_repeat())


def test_staged_removal_is_invisible_to_independent_snapshots() -> None:
    from datetime import UTC, datetime, timedelta
    from pathlib import Path
    from runpy import run_path
    from types import MappingProxyType, SimpleNamespace
    from uuid import UUID

    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchRemovalStageAck,
    )
    from marketplace.discovery.application.saved_search_validation import (
        validate_owner_records,
    )
    from marketplace.discovery.domain.criteria import KeywordFilter
    from marketplace.discovery.domain.saved_search import (
        MAX_ACTIVE_SAVED_SEARCHES_PER_OWNER,
        DuplicateSavedSearchError,
        SavedSearch,
        SavedSearchCriteria,
        SavedSearchQuotaExceededError,
        check_owner_creation_invariants,
    )
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    removed_at = when + timedelta(seconds=1)
    owner = UserId(UUID(int=999))
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, when
        ),
    )

    def own_fixture(n: int, keyword: str) -> SavedSearch:
        return SavedSearch.create(
            saved_search_id=SavedSearchId(UUID(int=n)),
            owner_user_id=owner,
            criteria=SavedSearchCriteria(keyword=KeywordFilter(keyword)),
            created_at=when,
        )

    active = tuple(
        own_fixture(n, f"fixture {n}")
        for n in range(1, MAX_ACTIVE_SAVED_SEARCHES_PER_OWNER + 1)
    )
    original = active[0]
    proposal = SavedSearch.restore(
        saved_search_id=original.saved_search_id,
        owner_user_id=owner,
        criteria=original.criteria,
        name=original.name,
        alerts_enabled=False,
        created_at=when,
        updated_at=removed_at,
        removed_at=removed_at,
    )
    # Pure invariant probes only, never persisted or submitted to a write operation.
    unique = own_fixture(100, "unique fixture")
    duplicate = own_fixture(101, "fixture 1")
    source = SimpleNamespace(
        required_legal_versions=versions,
        users=MappingProxyType({actor.telegram_user_id: user}),
        removal_access_by_user=MappingProxyType({owner: True}),
        saved_searches=MappingProxyType({r.saved_search_id: r for r in active}),
    )
    factory = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "InMemorySavedSearchRemovalUnitOfWork"
    ]

    async def verify_reader(session: _ObservedRemovalSession) -> None:
        assert session.required_legal_versions == versions
        assert (
            await session.identity_lookup.get_by_telegram_user_id(
                actor.telegram_user_id
            )
            == user
        )
        assert (
            await session.removal_access_policy.can_remove_saved_searches(owner) is True
        )
        # Narrow read-only removal interface has get_by_id, not a list or write API.
        observed = tuple(
            [await session.saved_searches.get_by_id(r.saved_search_id) for r in active]
        )
        assert observed == active and observed[0] is original
        existing = validate_owner_records(
            owner, cast(tuple[SavedSearch, ...], observed)
        )
        assert len(existing) == MAX_ACTIVE_SAVED_SEARCHES_PER_OWNER
        assert all(not record.is_removed for record in existing)
        with pytest.raises(SavedSearchQuotaExceededError):
            check_owner_creation_invariants(owner, existing, unique)
        with pytest.raises(DuplicateSavedSearchError):
            check_owner_creation_invariants(owner, existing, duplicate)

    async def scenario() -> None:
        async with factory(source) as earlier:
            await verify_reader(earlier)
            async with factory(source) as staging:
                assert staging.required_legal_versions == versions
                assert (
                    await staging.identity_lookup.get_by_telegram_user_id(
                        actor.telegram_user_id
                    )
                    == user
                )
                assert (
                    await staging.removal_access_policy.can_remove_saved_searches(owner)
                    is True
                )
                assert (
                    await staging.saved_searches.get_by_id(original.saved_search_id)
                    is original
                )
                assert (
                    await staging.stage_removal(original, proposal)
                    is SavedSearchRemovalStageAck.STAGED
                )
                assert staging._private_stage == (original, proposal)
                await verify_reader(earlier)
                async with factory(source) as fresh:
                    await verify_reader(fresh)
                assert staging._private_stage == (original, proposal)
                assert tuple(source.saved_searches.values()) == active
        assert tuple(source.saved_searches.values()) == active

    asyncio.run(scenario())


def test_removal_rollback_discards_stage_once() -> None:
    from datetime import UTC, datetime, timedelta
    from pathlib import Path
    from runpy import run_path
    from types import MappingProxyType, SimpleNamespace
    from uuid import UUID

    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchRemovalStageAck,
    )
    from marketplace.discovery.domain.criteria import KeywordFilter
    from marketplace.discovery.domain.saved_search import (
        SavedSearch,
        SavedSearchCriteria,
    )
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    removed_at = when + timedelta(seconds=1)
    owner = UserId(UUID(int=2))
    requested_id = SavedSearchId(UUID(int=1))
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, when
        ),
    )
    criteria = SavedSearchCriteria(keyword=KeywordFilter("fixture"))
    original = SavedSearch.create(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=criteria,
        created_at=when,
    )
    proposal = SavedSearch.restore(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=criteria,
        name=None,
        alerts_enabled=False,
        created_at=when,
        updated_at=removed_at,
        removed_at=removed_at,
    )
    source = SimpleNamespace(
        required_legal_versions=versions,
        users=MappingProxyType({actor.telegram_user_id: user}),
        removal_access_by_user=MappingProxyType({owner: True}),
        saved_searches=MappingProxyType({requested_id: original}),
    )
    factory = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "InMemorySavedSearchRemovalUnitOfWork"
    ]

    async def observe_then_rollback() -> None:
        manager = factory(source)
        async with manager as session:
            assert session.required_legal_versions == versions
            assert (
                await session.identity_lookup.get_by_telegram_user_id(
                    actor.telegram_user_id
                )
                == user
            )
            assert (
                await session.removal_access_policy.can_remove_saved_searches(owner)
                is True
            )
            assert await session.saved_searches.get_by_id(requested_id) is original
            assert (
                await session.stage_removal(original, proposal)
                is SavedSearchRemovalStageAck.STAGED
            )
            assert session._private_stage == (original, proposal)
            assert source.saved_searches[requested_id] is original
            assert session.rollbacks == 0
            assert await session.rollback() is None
            assert source.saved_searches[requested_id] is original
            assert not original.is_removed and original.updated_at == when
            assert (session._private_stage, session.rollbacks) == (None, 1)
        # Context exit must not perform another rollback after explicit discard.
        assert manager._private_stage is None
        assert manager.rollbacks == 1
        assert source.saved_searches[requested_id] is original

    asyncio.run(observe_then_rollback())


@pytest.mark.parametrize("ordinary_failure", [False, True])
def test_removal_exit_discards_private_stage_once(ordinary_failure: bool) -> None:
    from datetime import UTC, datetime, timedelta
    from pathlib import Path
    from runpy import run_path
    from types import MappingProxyType, SimpleNamespace
    from uuid import UUID

    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchRemovalStageAck,
    )
    from marketplace.discovery.domain.criteria import KeywordFilter
    from marketplace.discovery.domain.saved_search import (
        SavedSearch,
        SavedSearchCriteria,
    )
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    removed_at = when + timedelta(seconds=1)
    owner = UserId(UUID(int=2))
    requested_id = SavedSearchId(UUID(int=1))
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, when
        ),
    )
    criteria = SavedSearchCriteria(keyword=KeywordFilter("fixture"))
    original = SavedSearch.create(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=criteria,
        created_at=when,
    )
    proposal = SavedSearch.restore(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=criteria,
        name=None,
        alerts_enabled=False,
        created_at=when,
        updated_at=removed_at,
        removed_at=removed_at,
    )
    source = SimpleNamespace(
        required_legal_versions=versions,
        users=MappingProxyType({actor.telegram_user_id: user}),
        removal_access_by_user=MappingProxyType({owner: True}),
        saved_searches=MappingProxyType({requested_id: original}),
    )
    factory = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "InMemorySavedSearchRemovalUnitOfWork"
    ]
    manager = factory(source)
    primary = ValueError("Synthetic context failure")

    async def observe_then_exit() -> None:
        async with manager as session:
            assert session.required_legal_versions == versions
            assert (
                await session.identity_lookup.get_by_telegram_user_id(
                    actor.telegram_user_id
                )
                == user
            )
            assert (
                await session.removal_access_policy.can_remove_saved_searches(owner)
                is True
            )
            assert await session.saved_searches.get_by_id(requested_id) is original
            assert (
                await session.stage_removal(original, proposal)
                is SavedSearchRemovalStageAck.STAGED
            )
            assert session._private_stage == (original, proposal)
            assert session.rollbacks == 0
            assert source.saved_searches[requested_id] is original
            assert not original.is_removed and original.updated_at == when
            if ordinary_failure:
                raise primary

    if ordinary_failure:
        with pytest.raises(ValueError) as caught:
            asyncio.run(observe_then_exit())
        assert caught.value is primary
    else:
        asyncio.run(observe_then_exit())
    assert source.saved_searches[requested_id] is original
    assert not original.is_removed and original.updated_at == when
    assert (manager._private_stage, manager.rollbacks) == (None, 1)


@pytest.mark.parametrize(
    "terminal", ["explicit-rollback", "closed-after-stage", "closed-without-stage"]
)
def test_stage_rejects_rolled_back_and_closed_sessions(terminal: str) -> None:
    from datetime import UTC, datetime, timedelta
    from pathlib import Path
    from runpy import run_path
    from types import MappingProxyType, SimpleNamespace
    from uuid import UUID

    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchRemovalStageAck,
    )
    from marketplace.discovery.domain.criteria import KeywordFilter
    from marketplace.discovery.domain.saved_search import (
        SavedSearch,
        SavedSearchCriteria,
    )
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    removed_at = when + timedelta(seconds=1)
    owner = UserId(UUID(int=2))
    requested_id = SavedSearchId(UUID(int=1))
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, when
        ),
    )
    criteria = SavedSearchCriteria(keyword=KeywordFilter("fixture"))
    original = SavedSearch.create(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=criteria,
        created_at=when,
    )
    proposal = SavedSearch.restore(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=criteria,
        name=None,
        alerts_enabled=False,
        created_at=when,
        updated_at=removed_at,
        removed_at=removed_at,
    )
    source = SimpleNamespace(
        required_legal_versions=versions,
        users=MappingProxyType({actor.telegram_user_id: user}),
        removal_access_by_user=MappingProxyType({owner: True}),
        saved_searches=MappingProxyType({requested_id: original}),
    )
    factory = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "InMemorySavedSearchRemovalUnitOfWork"
    ]

    async def verify_terminal() -> None:
        manager = factory(source)
        async with manager as session:
            assert session.required_legal_versions == versions
            assert (
                await session.identity_lookup.get_by_telegram_user_id(
                    actor.telegram_user_id
                )
                == user
            )
            assert (
                await session.removal_access_policy.can_remove_saved_searches(owner)
                is True
            )
            assert await session.saved_searches.get_by_id(requested_id) is original
            if terminal != "closed-without-stage":
                assert (
                    await session.stage_removal(original, proposal)
                    is SavedSearchRemovalStageAck.STAGED
                )
                assert session._private_stage == (original, proposal)
            if terminal == "explicit-rollback":
                await session.rollback()
                assert session._private_stage is None and session.rollbacks == 1
                with pytest.raises(RuntimeError) as rolled_back:
                    await session.stage_removal(original, proposal)
                assert type(rolled_back.value) is RuntimeError
        count = 0 if terminal == "closed-without-stage" else 1
        assert manager._private_stage is None and manager.rollbacks == count
        assert source.saved_searches[requested_id] is original
        assert not original.is_removed and original.updated_at == when
        with pytest.raises(RuntimeError) as inactive:
            await manager.stage_removal(original, proposal)
        assert type(inactive.value) is RuntimeError
        # No stage or read operation may run after attempted reentry; if missing
        # guard lets entry succeed, immediately leave an empty context, then fail.
        with pytest.raises(RuntimeError) as reentry:
            async with manager:
                pass
        assert type(reentry.value) is RuntimeError
        assert manager._private_stage is None and manager.rollbacks == count
        assert source.saved_searches[requested_id] is original

    asyncio.run(verify_terminal())


@pytest.mark.parametrize(
    "lifecycle", ["active-missing-stage", "inactive", "closed", "rolled-back"]
)
def test_commit_rejects_missing_stage_and_invalid_lifecycle(lifecycle: str) -> None:
    from datetime import UTC, datetime, timedelta
    from pathlib import Path
    from runpy import run_path
    from types import MappingProxyType, SimpleNamespace
    from uuid import UUID

    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchRemovalStageAck,
    )
    from marketplace.discovery.domain.criteria import KeywordFilter
    from marketplace.discovery.domain.saved_search import (
        SavedSearch,
        SavedSearchCriteria,
    )
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    removed_at = when + timedelta(seconds=1)
    owner = UserId(UUID(int=2))
    requested_id = SavedSearchId(UUID(int=1))
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, when
        ),
    )
    criteria = SavedSearchCriteria(keyword=KeywordFilter("fixture"))
    original = SavedSearch.create(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=criteria,
        created_at=when,
    )
    proposal = SavedSearch.restore(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=criteria,
        name=None,
        alerts_enabled=False,
        created_at=when,
        updated_at=removed_at,
        removed_at=removed_at,
    )
    source = SimpleNamespace(
        required_legal_versions=versions,
        users=MappingProxyType({actor.telegram_user_id: user}),
        removal_access_by_user=MappingProxyType({owner: True}),
        saved_searches=MappingProxyType({requested_id: original}),
    )
    factory = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "InMemorySavedSearchRemovalUnitOfWork"
    ]
    manager = factory(source)

    def reject_lifecycle() -> None:
        previous = (
            manager._private_stage,
            manager.rollbacks,
            manager._active,
            manager._closed,
            manager._rolled_back,
        )
        assert manager._private_stage is None
        # Pure validation-only boundary; no commit/receipt or publication operation.
        with pytest.raises(RuntimeError) as caught:
            manager._validate_commit_lifecycle()
        assert type(caught.value) is RuntimeError
        assert (
            manager._private_stage,
            manager.rollbacks,
            manager._active,
            manager._closed,
            manager._rolled_back,
        ) == previous
        assert source.saved_searches[requested_id] is original
        assert not original.is_removed and original.updated_at == when

    async def verify() -> None:
        if lifecycle == "inactive":
            assert (
                not manager._active and not manager._closed and not manager._rolled_back
            )
            reject_lifecycle()
            return
        async with manager as session:
            assert session.required_legal_versions == versions
            assert (
                await session.identity_lookup.get_by_telegram_user_id(
                    actor.telegram_user_id
                )
                == user
            )
            assert (
                await session.removal_access_policy.can_remove_saved_searches(owner)
                is True
            )
            assert await session.saved_searches.get_by_id(requested_id) is original
            if lifecycle == "active-missing-stage":
                assert session._active and session._private_stage is None
                reject_lifecycle()
            elif lifecycle == "rolled-back":
                assert (
                    await session.stage_removal(original, proposal)
                    is SavedSearchRemovalStageAck.STAGED
                )
                assert session._private_stage == (original, proposal)
                await session.rollback()
                assert (
                    session._rolled_back
                    and not session._active
                    and session.rollbacks == 1
                )
                reject_lifecycle()
        if lifecycle == "closed":
            assert manager._closed and not manager._active and not manager._rolled_back
            reject_lifecycle()

    asyncio.run(verify())


def test_commit_requires_current_authoritative_rechecks() -> None:
    from datetime import UTC, datetime, timedelta
    from pathlib import Path
    from runpy import run_path
    from types import MappingProxyType
    from uuid import UUID

    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchRemovalStageAck,
    )
    from marketplace.discovery.domain.criteria import KeywordFilter
    from marketplace.discovery.domain.saved_search import (
        SavedSearch,
        SavedSearchCriteria,
    )
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    owner = UserId(UUID(int=2))
    requested_id = SavedSearchId(UUID(int=1))
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, when
        ),
    )
    original = SavedSearch.create(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=SavedSearchCriteria(keyword=KeywordFilter("fixture")),
        created_at=when,
    )
    proposal = original.remove(
        owner_user_id=owner, removed_at=when + timedelta(seconds=1)
    )
    observations: list[str] = []
    users = MappingProxyType({actor.telegram_user_id: user})
    permissions = MappingProxyType({owner: True})
    records = MappingProxyType({requested_id: original})

    class RecordingSource:
        @property
        def required_legal_versions(self) -> RequiredLegalVersions:
            observations.append("legal")
            return versions

        @property
        def users(self) -> MappingProxyType[TelegramUserId, RegisteredUser]:
            observations.append("identity")
            return users

        @property
        def removal_access_by_user(self) -> MappingProxyType[UserId, bool]:
            observations.append("permission")
            return permissions

        @property
        def saved_searches(self) -> MappingProxyType[SavedSearchId, SavedSearch]:
            observations.append("target")
            return records

    factory = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "InMemorySavedSearchRemovalUnitOfWork"
    ]

    async def verify() -> None:
        async with factory(RecordingSource()) as session:
            assert observations == ["legal", "identity", "permission", "target"]
            assert session.required_legal_versions == versions
            assert (
                await session.identity_lookup.get_by_telegram_user_id(
                    actor.telegram_user_id
                )
                is user
            )
            assert (
                await session.removal_access_policy.can_remove_saved_searches(owner)
                is True
            )
            assert await session.saved_searches.get_by_id(requested_id) is original
            assert (
                await session.stage_removal(original, proposal)
                is SavedSearchRemovalStageAck.STAGED
            )
            assert session._private_stage == (original, proposal)
            session._validate_commit_lifecycle()
            assert observations == ["legal", "identity", "permission", "target"]
            assert session._active and session.rollbacks == 0
            before = len(observations)
            # Pure non-publishing boundary: observe fresh authoritative values,
            # without a commit call, receipt, acknowledgment, or source mutation.
            current = session._observe_current_authority()
            assert observations[before:] == [
                "legal",
                "identity",
                "permission",
                "target",
            ]
            assert current == (versions, user, True, original)
            assert session._private_stage == (original, proposal)
            assert session._active and session.rollbacks == 0
            assert records[requested_id] is original
            assert not original.is_removed and original.updated_at == when

    asyncio.run(verify())


@pytest.mark.parametrize(
    "drift",
    [
        "registration-absent",
        "terms-version",
        "privacy-version",
        "terms-withdrawn",
        "privacy-withdrawn",
        "permission-denied",
        "permission-absent",
        "permission-malformed",
    ],
)
def test_commit_rejects_authority_and_target_drift(drift: str) -> None:
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta
    from pathlib import Path
    from runpy import run_path
    from types import MappingProxyType
    from uuid import UUID

    from marketplace.discovery.application.saved_search_ports import (
        ConcurrentSavedSearchUpdateError,
        SavedSearchRemovalStageAck,
    )
    from marketplace.discovery.domain.criteria import KeywordFilter
    from marketplace.discovery.domain.saved_search import (
        SavedSearch,
        SavedSearchCriteria,
    )
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    owner = UserId(UUID(int=2))
    requested_id = SavedSearchId(UUID(int=1))
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, when
        ),
    )
    original = SavedSearch.create(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=SavedSearchCriteria(keyword=KeywordFilter("fixture")),
        created_at=when,
    )
    proposal = original.remove(
        owner_user_id=owner, removed_at=when + timedelta(seconds=1)
    )
    observations: list[str] = []
    current_versions = versions
    current_user: RegisteredUser | None = user
    current_permission: object = True
    records = MappingProxyType({requested_id: original})

    class RecordingSource:
        @property
        def required_legal_versions(self) -> RequiredLegalVersions:
            observations.append("legal")
            return current_versions

        @property
        def users(self) -> MappingProxyType[TelegramUserId, RegisteredUser]:
            observations.append("identity")
            values = (
                {} if current_user is None else {actor.telegram_user_id: current_user}
            )
            return MappingProxyType(values)

        @property
        def removal_access_by_user(self) -> MappingProxyType[UserId, bool]:
            observations.append("permission")
            values = (
                {}
                if current_permission is None
                else {owner: cast(bool, current_permission)}
            )
            return MappingProxyType(values)

        @property
        def saved_searches(self) -> MappingProxyType[SavedSearchId, SavedSearch]:
            observations.append("target")
            return records

    factory = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "InMemorySavedSearchRemovalUnitOfWork"
    ]

    async def verify() -> None:
        nonlocal current_versions, current_user, current_permission
        async with factory(RecordingSource()) as session:
            assert observations == ["legal", "identity", "permission", "target"]
            assert session.required_legal_versions == versions
            assert (
                await session.identity_lookup.get_by_telegram_user_id(
                    actor.telegram_user_id
                )
                is user
            )
            assert (
                await session.removal_access_policy.can_remove_saved_searches(owner)
                is True
            )
            assert await session.saved_searches.get_by_id(requested_id) is original
            assert (
                await session.stage_removal(original, proposal)
                is SavedSearchRemovalStageAck.STAGED
            )
            assert session._private_stage == (original, proposal)
            session._validate_commit_lifecycle()
            # Change only the independent benign synthetic authority, never the
            # committed target or the previously captured session observations.
            if drift == "registration-absent":
                current_user = None
            elif drift == "terms-version":
                current_versions = RequiredLegalVersions(
                    "terms-new", versions.privacy_notice_version
                )
            elif drift == "privacy-version":
                current_versions = RequiredLegalVersions(
                    versions.terms_version, "privacy-new"
                )
            elif drift == "terms-withdrawn":
                current_user = replace(user, terms_acceptance=None)
            elif drift == "privacy-withdrawn":
                current_user = replace(user, privacy_notice_acknowledgment=None)
            elif drift == "permission-denied":
                current_permission = False
            elif drift == "permission-absent":
                current_permission = None
            elif drift == "permission-malformed":
                current_permission = 1
            else:
                pytest.fail("Unknown synthetic drift fixture")
            before = len(observations)
            current = session._observe_current_authority()
            assert observations[before:] == [
                "legal",
                "identity",
                "permission",
                "target",
            ]
            assert current[0] == current_versions and current[1] is current_user
            assert current[2] is current_permission and current[3] is original
            assert (
                current[0] != versions or current[1] != user or current[2] is not True
            )
            # Validation alone has no commit, receipt, acknowledgment, or mutation.
            with pytest.raises(ConcurrentSavedSearchUpdateError) as caught:
                session._validate_current_authority(current)
            assert type(caught.value) is ConcurrentSavedSearchUpdateError
            assert caught.value.__cause__ is None and caught.value.__context__ is None
            assert session._private_stage == (original, proposal)
            assert session._active and session.rollbacks == 0
            assert records[requested_id] is original
            assert not original.is_removed and original.updated_at == when

    asyncio.run(verify())


@pytest.mark.parametrize(
    "drift",
    ["missing", "removed", "name", "criteria", "alerts", "updated-at", "created-at"],
)
def test_commit_rejects_authority_and_target_drift_for_own_record(drift: str) -> None:
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta
    from pathlib import Path
    from runpy import run_path
    from types import MappingProxyType
    from uuid import UUID

    from marketplace.discovery.application.saved_search_ports import (
        ConcurrentSavedSearchUpdateError,
        SavedSearchRemovalStageAck,
    )
    from marketplace.discovery.application.saved_search_validation import (
        validate_stored_record,
    )
    from marketplace.discovery.domain.criteria import KeywordFilter
    from marketplace.discovery.domain.saved_search import (
        SavedSearch,
        SavedSearchCriteria,
    )
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    owner = UserId(UUID(int=2))
    requested_id = SavedSearchId(UUID(int=1))
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, when
        ),
    )
    original = SavedSearch.create(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=SavedSearchCriteria(keyword=KeywordFilter("fixture")),
        created_at=when,
    )
    proposal = original.remove(
        owner_user_id=owner, removed_at=when + timedelta(seconds=1)
    )
    observations: list[str] = []
    users = MappingProxyType({actor.telegram_user_id: user})
    permissions = MappingProxyType({owner: True})
    original_records = MappingProxyType({requested_id: original})
    current_record: SavedSearch | None = original

    class RecordingSource:
        @property
        def required_legal_versions(self) -> RequiredLegalVersions:
            observations.append("legal")
            return versions

        @property
        def users(self) -> MappingProxyType[TelegramUserId, RegisteredUser]:
            observations.append("identity")
            return users

        @property
        def removal_access_by_user(self) -> MappingProxyType[UserId, bool]:
            observations.append("permission")
            return permissions

        @property
        def saved_searches(self) -> MappingProxyType[SavedSearchId, SavedSearch]:
            observations.append("target")
            values = {} if current_record is None else {requested_id: current_record}
            return MappingProxyType(values)

    factory = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "InMemorySavedSearchRemovalUnitOfWork"
    ]

    async def verify() -> None:
        nonlocal current_record
        async with factory(RecordingSource()) as session:
            assert observations == ["legal", "identity", "permission", "target"]
            assert session.required_legal_versions == versions
            assert (
                await session.identity_lookup.get_by_telegram_user_id(
                    actor.telegram_user_id
                )
                is user
            )
            assert (
                await session.removal_access_policy.can_remove_saved_searches(owner)
                is True
            )
            assert await session.saved_searches.get_by_id(requested_id) is original
            assert (
                await session.stage_removal(original, proposal)
                is SavedSearchRemovalStageAck.STAGED
            )
            assert session._private_stage == (original, proposal)
            session._validate_commit_lifecycle()
            before = len(observations)
            unchanged = session._observe_current_authority()
            assert observations[before:] == [
                "legal",
                "identity",
                "permission",
                "target",
            ]
            assert unchanged == (versions, user, True, original)
            session._validate_current_authority(unchanged)

            # Replace only the independent synthetic own target observation.
            if drift == "missing":
                current_record = None
            elif drift == "removed":
                current_record = original.remove(
                    owner_user_id=owner, removed_at=when + timedelta(seconds=2)
                )
            elif drift == "name":
                current_record = replace(original, name="Synthetic update")
            elif drift == "criteria":
                current_record = replace(
                    original,
                    criteria=SavedSearchCriteria(keyword=KeywordFilter("changed")),
                )
            elif drift == "alerts":
                current_record = replace(original, alerts_enabled=True)
            elif drift == "updated-at":
                current_record = replace(
                    original, updated_at=when + timedelta(seconds=2)
                )
            elif drift == "created-at":
                current_record = replace(
                    original, created_at=when - timedelta(seconds=1)
                )
            else:
                pytest.fail("Unknown synthetic target drift fixture")
            if current_record is not None:
                assert validate_stored_record(current_record) == current_record
                assert current_record.owner_user_id == owner
                assert current_record.saved_search_id == requested_id
                assert current_record != original
            before = len(observations)
            current = session._observe_current_authority()
            assert observations[before:] == [
                "legal",
                "identity",
                "permission",
                "target",
            ]
            assert current[:3] == (versions, user, True)
            assert current[3] is current_record and current[3] != original
            with pytest.raises(ConcurrentSavedSearchUpdateError) as caught:
                session._validate_current_authority(current)
            assert type(caught.value) is ConcurrentSavedSearchUpdateError
            assert caught.value.__cause__ is None and caught.value.__context__ is None
            assert session._private_stage == (original, proposal)
            assert session._active and session.rollbacks == 0
            assert original_records[requested_id] is original
            assert not original.is_removed and original.updated_at == when

    asyncio.run(verify())


@pytest.mark.parametrize(
    "case",
    [
        "unregistered",
        "requires-terms",
        "requires-privacy",
        "denied",
        "malformed-permission",
        "missing",
        "removed",
        "malformed-owner-metadata",
    ],
)
def test_removal_operation_enforces_authorization_and_privacy(
    case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta
    from uuid import UUID

    from marketplace.discovery.application import saved_search_removal
    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchAccessDeniedError,
        SavedSearchLegalRecordsRequiredError,
        SavedSearchNotFoundError,
        SavedSearchUnavailableError,
    )
    from marketplace.discovery.domain.criteria import KeywordFilter
    from marketplace.discovery.domain.saved_search import (
        SavedSearch,
        SavedSearchCriteria,
    )
    from marketplace.identity.application.ports import UnregisteredUserError
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    owner = UserId(UUID(int=2))
    requested_id = SavedSearchId(UUID(int=1))
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, when
        ),
    )
    original = SavedSearch.create(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=SavedSearchCriteria(keyword=KeywordFilter("fixture")),
        created_at=when,
    )
    removed = original.remove(
        owner_user_id=owner, removed_at=when + timedelta(seconds=1)
    )
    malformed = _incomplete_value(SavedSearch, saved_search_id=requested_id)
    events: list[str] = []
    real_metadata = saved_search_removal.validate_record_identity_and_owner
    real_content = saved_search_removal.validate_stored_record

    def observe_metadata(raw: object, target_id: SavedSearchId) -> UserId:
        events.append("metadata")
        return real_metadata(raw, target_id)

    def observe_content(raw: object) -> SavedSearch:
        events.append("content")
        return real_content(raw)

    def clock() -> datetime:
        events.append("unexpected-clock")
        return when

    monkeypatch.setattr(
        saved_search_removal, "validate_record_identity_and_owner", observe_metadata
    )
    monkeypatch.setattr(saved_search_removal, "validate_stored_record", observe_content)

    class RecordingProbe:
        """Only synthetic own/missing read responses; no stage or commit methods."""

        def acquire(self) -> RecordingProbe:
            events.append("factory")
            return self

        async def __aenter__(self) -> RecordingProbe:
            events.append("enter")
            return self

        async def __aexit__(self, *_: object) -> None:
            events.append("exit")

        @property
        def required_legal_versions(self) -> RequiredLegalVersions:
            events.append("legal")
            return versions

        @property
        def identity_lookup(self) -> RecordingProbe:
            events.append("identity-port")
            return self

        async def get_by_telegram_user_id(
            self, lookup: TelegramUserId
        ) -> RegisteredUser | None:
            assert lookup == actor.telegram_user_id
            events.append("identity")
            if case == "unregistered":
                return None
            if case == "requires-terms":
                return replace(user, terms_acceptance=None)
            if case == "requires-privacy":
                return replace(user, privacy_notice_acknowledgment=None)
            return user

        @property
        def removal_access_policy(self) -> RecordingProbe:
            events.append("permission-port")
            return self

        async def can_remove_saved_searches(self, observed_owner: UserId) -> bool:
            assert observed_owner == owner
            events.append("permission")
            if case == "denied":
                return False
            if case == "malformed-permission":
                return cast(bool, 1)
            return True

        @property
        def saved_searches(self) -> RecordingProbe:
            events.append("target-port")
            return self

        async def get_by_id(self, lookup: SavedSearchId) -> SavedSearch | None:
            assert lookup == requested_id
            events.append("target")
            if case == "missing":
                return None
            if case == "removed":
                return removed
            assert case == "malformed-owner-metadata"
            return malformed

    expected_events = ["factory", "enter", "legal", "identity-port", "identity"]
    expected_type: type[Exception]
    expected_message: str
    if case == "unregistered":
        expected_type, expected_message = (
            UnregisteredUserError,
            "Actor is not registered",
        )
    elif case in {"requires-terms", "requires-privacy"}:
        expected_type, expected_message = (
            SavedSearchLegalRecordsRequiredError,
            "Current required legal records are required",
        )
    else:
        expected_events.extend(["permission-port", "permission"])
        if case == "denied":
            expected_type, expected_message = (
                SavedSearchAccessDeniedError,
                "Saved search removal is denied",
            )
        elif case == "malformed-permission":
            expected_type, expected_message = (
                SavedSearchUnavailableError,
                "Saved search operation unavailable",
            )
        else:
            expected_events.extend(["target-port", "target"])
            if case == "removed":
                expected_events.extend(["metadata", "content"])
            elif case == "malformed-owner-metadata":
                expected_events.append("metadata")
            if case in {"missing", "removed"}:
                expected_type, expected_message = (
                    SavedSearchNotFoundError,
                    "Saved search not found",
                )
            else:
                expected_type, expected_message = (
                    SavedSearchUnavailableError,
                    "Saved search operation unavailable",
                )
    expected_events.append("exit")
    probe = RecordingProbe()
    service = SavedSearchRemovalService(
        cast(SavedSearchRemovalFactory, probe.acquire), clock=clock
    )
    with pytest.raises(expected_type) as caught:
        asyncio.run(
            service.remove_saved_search(actor=actor, saved_search_id=requested_id)
        )
    assert type(caught.value) is expected_type
    assert caught.value.args == (expected_message,)
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert not getattr(caught.value, "__notes__", ())
    assert events == expected_events
    assert not original.is_removed and removed.is_removed


@pytest.mark.parametrize(
    "failure",
    ["factory", "exit-descriptor", "entry", "malformed-entered", "noncallable-exit"],
)
def test_removal_acquisition_and_partial_entry_cleanup(failure: str) -> None:
    from uuid import UUID

    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchUnavailableError,
    )

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    requested_id = SavedSearchId(UUID(int=1))
    events: list[str] = []
    fault = RuntimeError("synthetic acquisition diagnostic")
    fault.add_note("synthetic acquisition note")
    clean = False

    class EmptyEntered:
        """Malformed entered object, without any protected port or storage."""

        @property
        def required_legal_versions(self) -> object:
            events.append("malformed-entered")
            raise fault

    class RecordingManager:
        """Records acquisition boundaries without acquiring an actual resource."""

        def acquire(self) -> RecordingManager:
            events.append("factory")
            if failure == "factory":
                raise fault
            return self

        async def __aenter__(self) -> EmptyEntered:
            nonlocal clean
            events.append("entry")
            if failure == "entry":
                events.append("partial-initialization")
                try:
                    raise fault
                finally:
                    clean = True
                    events.append("entry-self-cleanup")
            return EmptyEntered()

        @property
        def __aexit__(self) -> object:
            events.append("exit-descriptor")
            if failure == "exit-descriptor":
                raise fault
            if failure == "noncallable-exit":
                return None
            return self.close

        async def close(self, *_: object) -> None:
            events.append("exit")

    expected = {
        "factory": ["factory"],
        "exit-descriptor": ["factory", "exit-descriptor"],
        "entry": [
            "factory",
            "exit-descriptor",
            "entry",
            "partial-initialization",
            "entry-self-cleanup",
        ],
        "malformed-entered": [
            "factory",
            "exit-descriptor",
            "entry",
            "malformed-entered",
            "exit",
        ],
        "noncallable-exit": ["factory", "exit-descriptor"],
    }[failure]
    probe = RecordingManager()
    service = SavedSearchRemovalService(cast(SavedSearchRemovalFactory, probe.acquire))
    with pytest.raises(SavedSearchUnavailableError) as caught:
        asyncio.run(
            service.remove_saved_search(actor=actor, saved_search_id=requested_id)
        )
    assert type(caught.value) is SavedSearchUnavailableError
    assert caught.value.args == ("Saved search operation unavailable",)
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert not getattr(caught.value, "__notes__", ())
    assert events == expected
    assert clean is (failure == "entry")


def test_removal_operation_stages_exact_candidate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime, timedelta
    from uuid import UUID

    from marketplace.discovery.application import saved_search_removal
    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchUnavailableError,
    )
    from marketplace.discovery.domain.criteria import KeywordFilter
    from marketplace.discovery.domain.saved_search import (
        SavedSearch,
        SavedSearchCriteria,
    )
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    owner = UserId(UUID(int=2))
    requested_id = SavedSearchId(UUID(int=1))
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, when
        ),
    )
    criteria = SavedSearchCriteria(keyword=KeywordFilter("fixture"))
    source_fields: _SavedSearchFixtureFields = {
        "saved_search_id": requested_id,
        "owner_user_id": owner,
        "criteria": criteria,
        "name": "Fixture",
        "created_at": when,
    }
    updated_at = when + timedelta(seconds=1)
    removed_at = updated_at + timedelta(seconds=1)
    original = SavedSearch.restore(
        **source_fields, alerts_enabled=True, updated_at=updated_at
    )
    expected = SavedSearch.restore(
        **source_fields,
        alerts_enabled=False,
        updated_at=removed_at,
        removed_at=removed_at,
    )
    events: list[str] = []
    observed_candidates: list[SavedSearch] = []
    recorded_stage_requests: list[tuple[SavedSearch, SavedSearch]] = []
    real_validate = saved_search_removal.validate_stored_record

    def observe_validation(value: object) -> SavedSearch:
        validated = real_validate(value)
        if validated is original:
            events.append("owned-record-validated")
        else:
            assert validated == expected
            observed_candidates.append(validated)
            events.append("candidate-validated")
        return validated

    def clock() -> datetime:
        events.append("clock")
        return removed_at

    monkeypatch.setattr(
        saved_search_removal, "validate_stored_record", observe_validation
    )

    class StageOnlyRecorder:
        """Observe the requested synthetic pair only; no staging store, receipt or commit."""

        def acquire(self) -> StageOnlyRecorder:
            events.append("factory")
            return self

        async def __aenter__(self) -> StageOnlyRecorder:
            events.append("enter")
            return self

        async def __aexit__(self, *_: object) -> None:
            events.append("exit")

        @property
        def required_legal_versions(self) -> RequiredLegalVersions:
            events.append("legal")
            return versions

        @property
        def identity_lookup(self) -> StageOnlyRecorder:
            events.append("identity-port")
            return self

        async def get_by_telegram_user_id(
            self, lookup: TelegramUserId
        ) -> RegisteredUser:
            assert lookup == actor.telegram_user_id
            events.append("identity")
            return user

        @property
        def removal_access_policy(self) -> StageOnlyRecorder:
            events.append("permission-port")
            return self

        async def can_remove_saved_searches(self, observed_owner: UserId) -> bool:
            assert observed_owner == owner
            events.append("permission")
            return True

        @property
        def saved_searches(self) -> StageOnlyRecorder:
            events.append("target-port")
            return self

        async def get_by_id(self, lookup: SavedSearchId) -> SavedSearch:
            assert lookup == requested_id
            events.append("target")
            return original

        async def stage_removal(
            self, observed: SavedSearch, replacement: SavedSearch
        ) -> None:
            events.append("stage-request")
            recorded_stage_requests.append((observed, replacement))
            # Deliberately no acknowledgment or stored effect.

    probe = StageOnlyRecorder()
    service = SavedSearchRemovalService(
        cast(SavedSearchRemovalFactory, probe.acquire), clock=clock
    )
    with pytest.raises(SavedSearchUnavailableError) as caught:
        asyncio.run(
            service.remove_saved_search(actor=actor, saved_search_id=requested_id)
        )
    assert caught.value.args == ("Saved search operation unavailable",)
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    prior = [
        "factory",
        "enter",
        "legal",
        "identity-port",
        "identity",
        "permission-port",
        "permission",
        "target-port",
        "target",
        "owned-record-validated",
        "clock",
        "candidate-validated",
    ]
    assert events[: len(prior)] == prior
    assert observed_candidates == [expected] and observed_candidates[0] is not original
    assert (
        not original.is_removed
        and original.alerts_enabled
        and original.updated_at == updated_at
    )
    assert recorded_stage_requests == [(original, expected)]
    assert recorded_stage_requests[0][0] is original
    assert recorded_stage_requests[0][1] is observed_candidates[0]
    assert events == [*prior, "stage-request", "exit"]


@pytest.mark.parametrize(
    "malformed", ["none", "false", "true", "text", "foreign-enum", "integer"]
)
def test_invalid_stage_ack_prevents_commit(malformed: str) -> None:
    from datetime import UTC, datetime, timedelta
    from enum import Enum
    from uuid import UUID

    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchUnavailableError,
    )
    from marketplace.discovery.domain.criteria import KeywordFilter
    from marketplace.discovery.domain.saved_search import (
        SavedSearch,
        SavedSearchCriteria,
    )
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    owner = UserId(UUID(int=2))
    requested_id = SavedSearchId(UUID(int=1))
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, when
        ),
    )
    original = SavedSearch.create(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=SavedSearchCriteria(keyword=KeywordFilter("fixture")),
        created_at=when,
    )
    removed_at = when + timedelta(seconds=1)
    expected = original.remove(owner_user_id=owner, removed_at=removed_at)

    class UnrelatedAck(Enum):
        STAGED = "STAGED"

    malformed_ack: object = {
        "none": None,
        "false": False,
        "true": True,
        "text": "STAGED",
        "foreign-enum": UnrelatedAck.STAGED,
        "integer": 1,
    }[malformed]
    events: list[str] = []
    stage_requests: list[tuple[SavedSearch, SavedSearch]] = []
    returned: list[object] = []

    def clock() -> datetime:
        events.append("clock")
        return removed_at

    class AckRecorder:
        """Only recorded synthetic stage requests, no persistent mutation or commit capability."""

        def acquire(self) -> AckRecorder:
            events.append("factory")
            return self

        async def __aenter__(self) -> AckRecorder:
            events.append("enter")
            return self

        async def __aexit__(self, *_: object) -> None:
            events.append("exit")

        @property
        def required_legal_versions(self) -> RequiredLegalVersions:
            events.append("legal")
            return versions

        @property
        def identity_lookup(self) -> AckRecorder:
            events.append("identity-port")
            return self

        async def get_by_telegram_user_id(
            self, lookup: TelegramUserId
        ) -> RegisteredUser:
            assert lookup == actor.telegram_user_id
            events.append("identity")
            return user

        @property
        def removal_access_policy(self) -> AckRecorder:
            events.append("permission-port")
            return self

        async def can_remove_saved_searches(self, observed_owner: UserId) -> bool:
            assert observed_owner == owner
            events.append("permission")
            return True

        @property
        def saved_searches(self) -> AckRecorder:
            events.append("target-port")
            return self

        async def get_by_id(self, lookup: SavedSearchId) -> SavedSearch:
            assert lookup == requested_id
            events.append("target")
            return original

        async def stage_removal(
            self, observed: SavedSearch, replacement: SavedSearch
        ) -> object:
            events.append("stage")
            stage_requests.append((observed, replacement))
            returned.append(malformed_ack)
            return malformed_ack

        async def commit(self) -> None:
            # Records an unexpected attempt only; never acknowledges or stores.
            events.append("unexpected-commit")

    probe = AckRecorder()
    service = SavedSearchRemovalService(
        cast(SavedSearchRemovalFactory, probe.acquire), clock=clock
    )
    with pytest.raises(SavedSearchUnavailableError) as caught:
        asyncio.run(
            service.remove_saved_search(actor=actor, saved_search_id=requested_id)
        )
    assert type(caught.value) is SavedSearchUnavailableError
    assert caught.value.args == ("Saved search operation unavailable",)
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert not getattr(caught.value, "__notes__", ())
    assert stage_requests == [(original, expected)]
    assert stage_requests[0][0] is original
    assert len(returned) == 1 and returned[0] is malformed_ack
    assert events == [
        "factory",
        "enter",
        "legal",
        "identity-port",
        "identity",
        "permission-port",
        "permission",
        "target-port",
        "target",
        "clock",
        "stage",
        "exit",
    ]
    assert not original.is_removed and original.updated_at == when


@pytest.mark.parametrize(
    "value",
    ["none", "bool", "text", "foreign-enum", "integer", "equal-looking", "declared"],
)
def test_stage_ack_identity_predicate(value: str) -> None:
    from enum import Enum

    from marketplace.discovery.application import saved_search_removal
    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchRemovalStageAck,
        SavedSearchUnavailableError,
    )

    class UnrelatedAck(Enum):
        STAGED = "STAGED"

    equality_calls: list[object] = []

    class EqualLooking:
        def __eq__(self, other: object) -> bool:
            equality_calls.append(other)
            return True

    ack: object = {
        "none": None,
        "bool": True,
        "text": "STAGED",
        "foreign-enum": UnrelatedAck.STAGED,
        "integer": 1,
        "equal-looking": EqualLooking(),
        "declared": SavedSearchRemovalStageAck.STAGED,
    }[value]
    # Pure local value validation only; no transaction, stage, receipt or commit.
    if value == "declared":
        assert saved_search_removal._validate_stage_ack(ack) is None
    else:
        with pytest.raises(SavedSearchUnavailableError) as caught:
            saved_search_removal._validate_stage_ack(ack)
        assert type(caught.value) is SavedSearchUnavailableError
        assert caught.value.args == ("Saved search operation unavailable",)
        assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert equality_calls == []


@pytest.mark.parametrize("valid_marker", [False, True])
def test_stage_ack_predicate_is_invoked_after_exact_stage(
    valid_marker: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime, timedelta
    from uuid import UUID

    from marketplace.discovery.application import saved_search_removal
    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchRemovalStageAck,
        SavedSearchUnavailableError,
    )
    from marketplace.discovery.domain.criteria import KeywordFilter
    from marketplace.discovery.domain.saved_search import (
        SavedSearch,
        SavedSearchCriteria,
    )
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    owner = UserId(UUID(int=2))
    requested_id = SavedSearchId(UUID(int=1))
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, when
        ),
    )
    original = SavedSearch.create(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=SavedSearchCriteria(keyword=KeywordFilter("fixture")),
        created_at=when,
    )
    removed_at = when + timedelta(seconds=1)
    expected = original.remove(owner_user_id=owner, removed_at=removed_at)
    marker: object = SavedSearchRemovalStageAck.STAGED if valid_marker else "STAGED"
    events: list[str] = []
    stage_requests: list[tuple[SavedSearch, SavedSearch]] = []
    returned: list[object] = []
    validations: list[object] = []
    real_validate = saved_search_removal._validate_stage_ack

    def observe_validation(ack: object) -> None:
        events.append("validate-stage-ack")
        validations.append(ack)
        real_validate(ack)

    def clock() -> datetime:
        events.append("clock")
        return removed_at

    monkeypatch.setattr(saved_search_removal, "_validate_stage_ack", observe_validation)

    class AckRecorder:
        """Records the authorized synthetic stage request only, no storage or commit."""

        def acquire(self) -> AckRecorder:
            events.append("factory")
            return self

        async def __aenter__(self) -> AckRecorder:
            events.append("enter")
            return self

        async def __aexit__(self, *_: object) -> None:
            events.append("exit")

        @property
        def required_legal_versions(self) -> RequiredLegalVersions:
            events.append("legal")
            return versions

        @property
        def identity_lookup(self) -> AckRecorder:
            events.append("identity-port")
            return self

        async def get_by_telegram_user_id(
            self, lookup: TelegramUserId
        ) -> RegisteredUser:
            assert lookup == actor.telegram_user_id
            events.append("identity")
            return user

        @property
        def removal_access_policy(self) -> AckRecorder:
            events.append("permission-port")
            return self

        async def can_remove_saved_searches(self, observed_owner: UserId) -> bool:
            assert observed_owner == owner
            events.append("permission")
            return True

        @property
        def saved_searches(self) -> AckRecorder:
            events.append("target-port")
            return self

        async def get_by_id(self, lookup: SavedSearchId) -> SavedSearch:
            assert lookup == requested_id
            events.append("target")
            return original

        async def stage_removal(
            self, observed: SavedSearch, replacement: SavedSearch
        ) -> object:
            events.append("stage")
            stage_requests.append((observed, replacement))
            returned.append(marker)
            # Local recording-port marker only; no storage or commit receipt.
            return marker

    probe = AckRecorder()
    service = SavedSearchRemovalService(
        cast(SavedSearchRemovalFactory, probe.acquire), clock=clock
    )
    with pytest.raises(SavedSearchUnavailableError) as caught:
        asyncio.run(
            service.remove_saved_search(actor=actor, saved_search_id=requested_id)
        )
    assert caught.value.args == ("Saved search operation unavailable",)
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert stage_requests == [(original, expected)]
    assert stage_requests[0][0] is original
    assert len(returned) == 1 and returned[0] is marker
    prior = [
        "factory",
        "enter",
        "legal",
        "identity-port",
        "identity",
        "permission-port",
        "permission",
        "target-port",
        "target",
        "clock",
        "stage",
    ]
    assert events[: len(prior)] == prior and events.count("exit") == 1
    assert not original.is_removed and original.updated_at == when
    assert len(validations) == 1 and validations[0] is marker
    assert events == [*prior, "validate-stage-ack", "exit"]


def test_removal_operation_requests_guarded_commit_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime, timedelta
    from uuid import UUID

    from marketplace.discovery.application import saved_search_removal
    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchRemovalStageAck,
        SavedSearchUnavailableError,
    )
    from marketplace.discovery.domain.criteria import KeywordFilter
    from marketplace.discovery.domain.saved_search import (
        SavedSearch,
        SavedSearchCriteria,
    )
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    owner = UserId(UUID(int=2))
    requested_id = SavedSearchId(UUID(int=1))
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, when
        ),
    )
    original = SavedSearch.create(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=SavedSearchCriteria(keyword=KeywordFilter("fixture")),
        created_at=when,
    )
    removed_at = when + timedelta(seconds=1)
    expected = original.remove(owner_user_id=owner, removed_at=removed_at)
    events: list[str] = []
    stage_requests: list[tuple[SavedSearch, SavedSearch]] = []
    validated_markers: list[object] = []
    commit_requests: list[None] = []
    real_validate = saved_search_removal._validate_stage_ack

    def observe_validation(ack: object) -> None:
        real_validate(ack)
        validated_markers.append(ack)
        events.append("validated-stage-marker")

    def clock() -> datetime:
        events.append("clock")
        return removed_at

    monkeypatch.setattr(saved_search_removal, "_validate_stage_ack", observe_validation)

    class NonPublishingRecorder:
        """Only records synthetic requests; no storage or committed receipt."""

        def acquire(self) -> NonPublishingRecorder:
            events.append("factory")
            return self

        async def __aenter__(self) -> NonPublishingRecorder:
            events.append("enter")
            return self

        async def __aexit__(self, *_: object) -> None:
            events.append("exit")

        @property
        def required_legal_versions(self) -> RequiredLegalVersions:
            events.append("legal")
            return versions

        @property
        def identity_lookup(self) -> NonPublishingRecorder:
            events.append("identity-port")
            return self

        async def get_by_telegram_user_id(
            self, lookup: TelegramUserId
        ) -> RegisteredUser:
            assert lookup == actor.telegram_user_id
            events.append("identity")
            return user

        @property
        def removal_access_policy(self) -> NonPublishingRecorder:
            events.append("permission-port")
            return self

        async def can_remove_saved_searches(self, observed_owner: UserId) -> bool:
            assert observed_owner == owner
            events.append("permission")
            return True

        @property
        def saved_searches(self) -> NonPublishingRecorder:
            events.append("target-port")
            return self

        async def get_by_id(self, lookup: SavedSearchId) -> SavedSearch:
            assert lookup == requested_id
            events.append("target")
            return original

        async def stage_removal(
            self, observed: SavedSearch, replacement: SavedSearch
        ) -> SavedSearchRemovalStageAck:
            events.append("stage-request")
            stage_requests.append((observed, replacement))
            # Authorized synthetic recording marker, not actual persistence.
            return SavedSearchRemovalStageAck.STAGED

        async def commit(self) -> None:
            assert validated_markers == [SavedSearchRemovalStageAck.STAGED]
            events.append("commit-request")
            commit_requests.append(None)
            # No committed receipt or mutation, so outward unavailable expected.

    probe = NonPublishingRecorder()
    service = SavedSearchRemovalService(
        cast(SavedSearchRemovalFactory, probe.acquire), clock=clock
    )
    with pytest.raises(SavedSearchUnavailableError) as caught:
        asyncio.run(
            service.remove_saved_search(actor=actor, saved_search_id=requested_id)
        )
    assert caught.value.args == ("Saved search operation unavailable",)
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert stage_requests == [(original, expected)] and stage_requests[0][0] is original
    assert (
        len(validated_markers) == 1
        and validated_markers[0] is SavedSearchRemovalStageAck.STAGED
    )
    prior = [
        "factory",
        "enter",
        "legal",
        "identity-port",
        "identity",
        "permission-port",
        "permission",
        "target-port",
        "target",
        "clock",
        "stage-request",
        "validated-stage-marker",
    ]
    assert events[: len(prior)] == prior and events.count("exit") == 1
    assert not original.is_removed and original.updated_at == when
    assert commit_requests == [None]
    assert events == [*prior, "commit-request", "exit"]


def _verify_nonpublishing_commit_fault(
    commit_ack: object, fault: Exception | None
) -> None:
    from datetime import UTC, datetime, timedelta
    from uuid import UUID

    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchRemovalStageAck,
        SavedSearchUnavailableError,
    )
    from marketplace.discovery.domain.criteria import KeywordFilter
    from marketplace.discovery.domain.saved_search import (
        SavedSearch,
        SavedSearchCriteria,
    )
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    owner = UserId(UUID(int=2))
    requested_id = SavedSearchId(UUID(int=1))
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, when
        ),
    )
    original = SavedSearch.create(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=SavedSearchCriteria(keyword=KeywordFilter("fixture")),
        created_at=when,
    )
    removed_at = when + timedelta(seconds=1)
    expected = original.remove(owner_user_id=owner, removed_at=removed_at)
    events: list[str] = []
    stage_requests: list[tuple[SavedSearch, SavedSearch]] = []
    returned: list[object] = []
    raised: list[Exception] = []
    commit_requests: list[None] = []

    def clock() -> datetime:
        events.append("clock")
        return removed_at

    class NonPublishingRecorder:
        """Records a synthetic request, no effect or committed receipt."""

        def acquire(self) -> NonPublishingRecorder:
            events.append("factory")
            return self

        async def __aenter__(self) -> NonPublishingRecorder:
            events.append("enter")
            return self

        async def __aexit__(self, *_: object) -> None:
            events.append("exit")

        @property
        def required_legal_versions(self) -> RequiredLegalVersions:
            events.append("legal")
            return versions

        @property
        def identity_lookup(self) -> NonPublishingRecorder:
            events.append("identity-port")
            return self

        async def get_by_telegram_user_id(
            self, lookup: TelegramUserId
        ) -> RegisteredUser:
            assert lookup == actor.telegram_user_id
            events.append("identity")
            return user

        @property
        def removal_access_policy(self) -> NonPublishingRecorder:
            events.append("permission-port")
            return self

        async def can_remove_saved_searches(self, observed_owner: UserId) -> bool:
            assert observed_owner == owner
            events.append("permission")
            return True

        @property
        def saved_searches(self) -> NonPublishingRecorder:
            events.append("target-port")
            return self

        async def get_by_id(self, lookup: SavedSearchId) -> SavedSearch:
            assert lookup == requested_id
            events.append("target")
            return original

        async def stage_removal(
            self, observed: SavedSearch, replacement: SavedSearch
        ) -> SavedSearchRemovalStageAck:
            events.append("stage")
            stage_requests.append((observed, replacement))
            return SavedSearchRemovalStageAck.STAGED

        async def commit(self) -> object:
            events.append("commit")
            commit_requests.append(None)
            if fault is not None:
                raised.append(fault)
                raise fault from RuntimeError("synthetic cause")
            returned.append(commit_ack)
            return commit_ack

    probe = NonPublishingRecorder()
    service = SavedSearchRemovalService(
        cast(SavedSearchRemovalFactory, probe.acquire), clock=clock
    )
    with pytest.raises(SavedSearchUnavailableError) as caught:
        asyncio.run(
            service.remove_saved_search(actor=actor, saved_search_id=requested_id)
        )
    assert type(caught.value) is SavedSearchUnavailableError
    assert caught.value.args == ("Saved search operation unavailable",)
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert not getattr(caught.value, "__notes__", ())
    assert stage_requests == [(original, expected)] and stage_requests[0][0] is original
    assert commit_requests == [None]
    if fault is None:
        assert len(returned) == 1 and returned[0] is commit_ack and raised == []
    else:
        assert len(raised) == 1 and raised[0] is fault and returned == []
    assert events == [
        "factory",
        "enter",
        "legal",
        "identity-port",
        "identity",
        "permission-port",
        "permission",
        "target-port",
        "target",
        "clock",
        "stage",
        "commit",
        "exit",
    ]
    assert not original.is_removed and original.updated_at == when


@pytest.mark.parametrize(
    "malformed", ["none", "bool", "text", "foreign-enum", "integer", "stage-marker"]
)
def test_invalid_commit_ack_prevents_completion(malformed: str) -> None:
    from enum import Enum

    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchRemovalStageAck,
    )

    class UnrelatedAck(Enum):
        COMMITTED = "COMMITTED"

    invalid = {
        "none": None,
        "bool": True,
        "text": "COMMITTED",
        "foreign-enum": UnrelatedAck.COMMITTED,
        "integer": 1,
        "stage-marker": SavedSearchRemovalStageAck.STAGED,
    }[malformed]
    _verify_nonpublishing_commit_fault(invalid, None)


def test_ambiguous_commit_does_not_retry() -> None:
    fault = RuntimeError("synthetic ambiguous commit diagnostic")
    fault.add_note("synthetic untrusted note")
    _verify_nonpublishing_commit_fault(None, fault)


@pytest.mark.parametrize(
    "value",
    [
        "none",
        "bool",
        "text",
        "foreign-enum",
        "integer",
        "stage-marker",
        "equal-looking",
        "declared",
    ],
)
def test_commit_ack_identity_predicate(value: str) -> None:
    from enum import Enum

    from marketplace.discovery.application import saved_search_removal
    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchRemovalCommitAck,
        SavedSearchRemovalStageAck,
        SavedSearchUnavailableError,
    )

    class UnrelatedAck(Enum):
        COMMITTED = "COMMITTED"

    equality_calls: list[object] = []

    class EqualLooking:
        def __eq__(self, other: object) -> bool:
            equality_calls.append(other)
            return True

    ack: object = {
        "none": None,
        "bool": True,
        "text": "COMMITTED",
        "foreign-enum": UnrelatedAck.COMMITTED,
        "integer": 1,
        "stage-marker": SavedSearchRemovalStageAck.STAGED,
        "equal-looking": EqualLooking(),
        "declared": SavedSearchRemovalCommitAck.COMMITTED,
    }[value]
    # Pure local value validation only; no transaction, resource or receipt.
    assert type(SavedSearchRemovalCommitAck.COMMITTED) is not type(
        SavedSearchRemovalStageAck.STAGED
    )
    if value == "declared":
        assert saved_search_removal._validate_commit_ack(ack) is None
    else:
        with pytest.raises(SavedSearchUnavailableError) as caught:
            saved_search_removal._validate_commit_ack(ack)
        assert type(caught.value) is SavedSearchUnavailableError
        assert caught.value.args == ("Saved search operation unavailable",)
        assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert equality_calls == []


@pytest.mark.parametrize("valid_marker", [False, True])
def test_commit_ack_predicate_is_invoked_after_guarded_commit(
    valid_marker: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime, timedelta
    from uuid import UUID

    from marketplace.discovery.application import saved_search_removal
    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchRemovalCommitAck,
        SavedSearchRemovalStageAck,
        SavedSearchUnavailableError,
    )
    from marketplace.discovery.domain.criteria import KeywordFilter
    from marketplace.discovery.domain.saved_search import (
        SavedSearch,
        SavedSearchCriteria,
    )
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    owner = UserId(UUID(int=2))
    requested_id = SavedSearchId(UUID(int=1))
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, when
        ),
    )
    original = SavedSearch.create(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=SavedSearchCriteria(keyword=KeywordFilter("fixture")),
        created_at=when,
    )
    removed_at = when + timedelta(seconds=1)
    expected = original.remove(owner_user_id=owner, removed_at=removed_at)
    marker: object = (
        SavedSearchRemovalCommitAck.COMMITTED if valid_marker else "COMMITTED"
    )
    events: list[str] = []
    stage_requests: list[tuple[SavedSearch, SavedSearch]] = []
    commit_requests: list[None] = []
    returned: list[object] = []
    validations: list[object] = []
    exit_validations: list[object] = []
    real_validate_stage = saved_search_removal._validate_stage_ack
    real_validate_commit = saved_search_removal._validate_commit_ack
    real_validate_exit = saved_search_removal._validate_exit_ack

    def observe_stage_validation(ack: object) -> None:
        real_validate_stage(ack)
        events.append("validated-stage-marker")

    def observe_commit_validation(ack: object) -> None:
        validations.append(ack)
        events.append("validate-commit-marker")
        real_validate_commit(ack)

    def observe_exit_validation(ack: object) -> None:
        real_validate_exit(ack)
        exit_validations.append(ack)

    def clock() -> datetime:
        events.append("clock")
        return removed_at

    monkeypatch.setattr(
        saved_search_removal, "_validate_stage_ack", observe_stage_validation
    )
    monkeypatch.setattr(
        saved_search_removal, "_validate_commit_ack", observe_commit_validation
    )
    if valid_marker:
        monkeypatch.setattr(
            saved_search_removal, "_validate_exit_ack", observe_exit_validation
        )

    class NonPublishingRecorder:
        """Records synthetic requests and local markers, never storage or actual receipt."""

        def acquire(self) -> NonPublishingRecorder:
            events.append("factory")
            return self

        async def __aenter__(self) -> NonPublishingRecorder:
            events.append("enter")
            return self

        async def __aexit__(self, *_: object) -> None:
            events.append("exit")

        @property
        def required_legal_versions(self) -> RequiredLegalVersions:
            events.append("legal")
            return versions

        @property
        def identity_lookup(self) -> NonPublishingRecorder:
            events.append("identity-port")
            return self

        async def get_by_telegram_user_id(
            self, lookup: TelegramUserId
        ) -> RegisteredUser:
            assert lookup == actor.telegram_user_id
            events.append("identity")
            return user

        @property
        def removal_access_policy(self) -> NonPublishingRecorder:
            events.append("permission-port")
            return self

        async def can_remove_saved_searches(self, observed_owner: UserId) -> bool:
            assert observed_owner == owner
            events.append("permission")
            return True

        @property
        def saved_searches(self) -> NonPublishingRecorder:
            events.append("target-port")
            return self

        async def get_by_id(self, lookup: SavedSearchId) -> SavedSearch:
            assert lookup == requested_id
            events.append("target")
            return original

        async def stage_removal(
            self, observed: SavedSearch, replacement: SavedSearch
        ) -> SavedSearchRemovalStageAck:
            events.append("stage")
            stage_requests.append((observed, replacement))
            return SavedSearchRemovalStageAck.STAGED

        async def commit(self) -> object:
            events.append("commit")
            commit_requests.append(None)
            returned.append(marker)
            # Local declared marker only, not a persisted outcome or receipt.
            return marker

    probe = NonPublishingRecorder()
    service = SavedSearchRemovalService(
        cast(SavedSearchRemovalFactory, probe.acquire), clock=clock
    )
    result: object = None
    observed_failure: SavedSearchUnavailableError | None = None
    if valid_marker:
        try:
            result = asyncio.run(
                service.remove_saved_search(actor=actor, saved_search_id=requested_id)
            )
        except SavedSearchUnavailableError as failure:
            observed_failure = failure
            assert failure.args == ("Saved search operation unavailable",)
            assert failure.__cause__ is None and failure.__context__ is None
    else:
        with pytest.raises(SavedSearchUnavailableError) as caught:
            asyncio.run(
                service.remove_saved_search(actor=actor, saved_search_id=requested_id)
            )
        assert caught.value.args == ("Saved search operation unavailable",)
        assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert stage_requests == [(original, expected)] and stage_requests[0][0] is original
    assert commit_requests == [None] and len(returned) == 1 and returned[0] is marker
    prior = [
        "factory",
        "enter",
        "legal",
        "identity-port",
        "identity",
        "permission-port",
        "permission",
        "target-port",
        "target",
        "clock",
        "stage",
        "validated-stage-marker",
        "commit",
    ]
    assert events[: len(prior)] == prior and events.count("exit") == 1
    assert not original.is_removed and original.updated_at == when
    assert len(validations) == 1 and validations[0] is marker
    assert events == [*prior, "validate-commit-marker", "exit"]
    if valid_marker:
        assert exit_validations == [None]
        assert result is True, (result, observed_failure, events, exit_validations)


@pytest.mark.parametrize(
    "boundary", ["factory", "entry-descriptor", "exit-descriptor", "entry"]
)
def test_removal_cleanup_and_cancellation_precedence_acquisition(boundary: str) -> None:
    from uuid import UUID

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    requested_id = SavedSearchId(UUID(int=1))
    events: list[str] = []
    fault = asyncio.CancelledError("synthetic cancellation diagnostic")
    fault.add_note("synthetic cancellation note")
    clean = False

    def cancel() -> None:
        raise fault from RuntimeError("synthetic cause")

    class EmptyRecorder:
        """Only acquisition events, no entered resource or protected port."""

        def acquire(self) -> EmptyRecorder:
            events.append("factory")
            if boundary == "factory":
                cancel()
            return self

        @property
        def __aenter__(self) -> object:
            events.append("entry-descriptor")
            if boundary == "entry-descriptor":
                cancel()
            return self.enter

        @property
        def __aexit__(self) -> object:
            events.append("exit-descriptor")
            if boundary == "exit-descriptor":
                cancel()
            return self.exit

        async def enter(self) -> object:
            nonlocal clean
            events.append("entry")
            assert boundary == "entry"
            events.append("partial-initialization")
            try:
                cancel()
            finally:
                clean = True
                events.append("entry-self-cleanup")
            return object()

        async def exit(self, *_: object) -> None:
            events.append("unexpected-exit")

    expected = {
        "factory": ["factory"],
        "entry-descriptor": ["factory", "entry-descriptor"],
        "exit-descriptor": ["factory", "entry-descriptor", "exit-descriptor"],
        "entry": [
            "factory",
            "entry-descriptor",
            "exit-descriptor",
            "entry",
            "partial-initialization",
            "entry-self-cleanup",
        ],
    }[boundary]
    probe = EmptyRecorder()
    service = SavedSearchRemovalService(cast(SavedSearchRemovalFactory, probe.acquire))
    with pytest.raises(asyncio.CancelledError) as caught:
        asyncio.run(
            service.remove_saved_search(actor=actor, saved_search_id=requested_id)
        )
    assert caught.value is fault
    assert events == expected
    assert clean is (boundary == "entry")
    assert (
        caught.value.args,
        tuple(getattr(caught.value, "__notes__", ())),
        caught.value.__cause__ is None,
        caught.value.__context__ is None,
    ) == ((), (), True, True)


@pytest.mark.parametrize(
    "boundary",
    ["legal", "identity", "permission", "target", "clock", "stage", "commit"],
)
def test_removal_cleanup_and_cancellation_precedence_primary(
    boundary: str,
) -> None:
    from datetime import UTC, datetime, timedelta
    from uuid import UUID

    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchRemovalStageAck,
    )
    from marketplace.discovery.domain.criteria import KeywordFilter
    from marketplace.discovery.domain.saved_search import (
        SavedSearch,
        SavedSearchCriteria,
    )
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    owner = UserId(UUID(int=2))
    requested_id = SavedSearchId(UUID(int=1))
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, when
        ),
    )
    original = SavedSearch.create(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=SavedSearchCriteria(keyword=KeywordFilter("fixture")),
        created_at=when,
    )
    removed_at = when + timedelta(seconds=1)
    expected = original.remove(owner_user_id=owner, removed_at=removed_at)
    fault = asyncio.CancelledError("synthetic primary cancellation diagnostic")
    fault.add_note("synthetic primary cancellation note")
    events: list[str] = []
    actual_faults: list[asyncio.CancelledError] = []
    stage_requests: list[tuple[SavedSearch, SavedSearch]] = []
    exit_args: list[tuple[object, ...]] = []

    def observe(event: str) -> None:
        events.append(event)
        if event == boundary:
            actual_faults.append(fault)
            raise fault from RuntimeError("synthetic underlying cause")

    def clock() -> datetime:
        observe("clock")
        return removed_at

    class NonPublishingRecorder:
        """Only synthetic own observations and request markers, no storage."""

        def acquire(self) -> NonPublishingRecorder:
            events.append("factory")
            return self

        async def __aenter__(self) -> NonPublishingRecorder:
            events.append("enter")
            return self

        async def __aexit__(self, *args: object) -> None:
            events.append("exit")
            exit_args.append(args)

        @property
        def required_legal_versions(self) -> RequiredLegalVersions:
            observe("legal")
            return versions

        @property
        def identity_lookup(self) -> NonPublishingRecorder:
            events.append("identity-port")
            return self

        async def get_by_telegram_user_id(
            self, lookup: TelegramUserId
        ) -> RegisteredUser:
            assert lookup == actor.telegram_user_id
            observe("identity")
            return user

        @property
        def removal_access_policy(self) -> NonPublishingRecorder:
            events.append("permission-port")
            return self

        async def can_remove_saved_searches(self, observed_owner: UserId) -> bool:
            assert observed_owner == owner
            observe("permission")
            return True

        @property
        def saved_searches(self) -> NonPublishingRecorder:
            events.append("target-port")
            return self

        async def get_by_id(self, lookup: SavedSearchId) -> SavedSearch:
            assert lookup == requested_id
            observe("target")
            return original

        async def stage_removal(
            self, observed: SavedSearch, replacement: SavedSearch
        ) -> SavedSearchRemovalStageAck:
            stage_requests.append((observed, replacement))
            observe("stage")
            return SavedSearchRemovalStageAck.STAGED

        async def commit(self) -> None:
            observe("commit")
            # No persistence or actual receipt; this case cancels before any return.

    probe = NonPublishingRecorder()
    service = SavedSearchRemovalService(
        cast(SavedSearchRemovalFactory, probe.acquire), clock=clock
    )
    with pytest.raises(asyncio.CancelledError) as caught:
        asyncio.run(
            service.remove_saved_search(actor=actor, saved_search_id=requested_id)
        )
    assert caught.value is fault
    assert len(actual_faults) == 1 and actual_faults[0] is fault
    ordered = [
        "factory",
        "enter",
        "legal",
        "identity-port",
        "identity",
        "permission-port",
        "permission",
        "target-port",
        "target",
        "clock",
        "stage",
        "commit",
    ]
    assert events == [*ordered[: ordered.index(boundary) + 1], "exit"]
    assert len(exit_args) == 1 and len(exit_args[0]) == 3
    assert exit_args[0][0] is asyncio.CancelledError and exit_args[0][1] is fault
    assert exit_args[0][2] is not None
    if boundary in {"stage", "commit"}:
        assert (
            stage_requests == [(original, expected)]
            and stage_requests[0][0] is original
        )
    else:
        assert stage_requests == []
    assert not original.is_removed and original.updated_at == when
    assert (
        caught.value.args,
        tuple(getattr(caught.value, "__notes__", ())),
        caught.value.__cause__ is None,
        caught.value.__context__ is None,
    ) == ((), (), True, True)


@pytest.mark.parametrize("primary_case", ["unregistered", "denied", "missing"])
def test_removal_cleanup_and_cancellation_precedence_ordinary_exit_fault(
    primary_case: str,
) -> None:
    from datetime import UTC, datetime
    from uuid import UUID

    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchAccessDeniedError,
        SavedSearchNotFoundError,
    )
    from marketplace.identity.application.ports import UnregisteredUserError
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    owner = UserId(UUID(int=2))
    requested_id = SavedSearchId(UUID(int=1))
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, when
        ),
    )
    events: list[str] = []
    actual_exit_faults: list[RuntimeError] = []
    exit_args: list[tuple[object, ...]] = []
    cleanup_fault = RuntimeError("synthetic cleanup diagnostic")
    cleanup_fault.add_note("synthetic cleanup note")

    class NonPublishingRecorder:
        """Only synthetic own/missing responses and a separately injected exit fault."""

        def acquire(self) -> NonPublishingRecorder:
            events.append("factory")
            return self

        async def __aenter__(self) -> NonPublishingRecorder:
            events.append("enter")
            return self

        async def __aexit__(self, *args: object) -> None:
            events.append("exit")
            exit_args.append(args)
            actual_exit_faults.append(cleanup_fault)
            raise cleanup_fault from RuntimeError("synthetic cleanup cause")

        @property
        def required_legal_versions(self) -> RequiredLegalVersions:
            events.append("legal")
            return versions

        @property
        def identity_lookup(self) -> NonPublishingRecorder:
            events.append("identity-port")
            return self

        async def get_by_telegram_user_id(
            self, lookup: TelegramUserId
        ) -> RegisteredUser | None:
            assert lookup == actor.telegram_user_id
            events.append("identity")
            return None if primary_case == "unregistered" else user

        @property
        def removal_access_policy(self) -> NonPublishingRecorder:
            events.append("permission-port")
            return self

        async def can_remove_saved_searches(self, observed_owner: UserId) -> bool:
            assert observed_owner == owner
            events.append("permission")
            return primary_case != "denied"

        @property
        def saved_searches(self) -> NonPublishingRecorder:
            events.append("target-port")
            return self

        async def get_by_id(self, lookup: SavedSearchId) -> None:
            assert lookup == requested_id and primary_case == "missing"
            events.append("target")
            return None

    expected_type, message, terminal = {
        "unregistered": (UnregisteredUserError, "Actor is not registered", "identity"),
        "denied": (
            SavedSearchAccessDeniedError,
            "Saved search removal is denied",
            "permission",
        ),
        "missing": (SavedSearchNotFoundError, "Saved search not found", "target"),
    }[primary_case]
    probe = NonPublishingRecorder()
    service = SavedSearchRemovalService(cast(SavedSearchRemovalFactory, probe.acquire))
    with pytest.raises(Exception) as caught:
        asyncio.run(
            service.remove_saved_search(actor=actor, saved_search_id=requested_id)
        )
    ordered = [
        "factory",
        "enter",
        "legal",
        "identity-port",
        "identity",
        "permission-port",
        "permission",
        "target-port",
        "target",
    ]
    assert events == [*ordered[: ordered.index(terminal) + 1], "exit"]
    assert len(actual_exit_faults) == 1 and actual_exit_faults[0] is cleanup_fault
    assert len(exit_args) == 1 and len(exit_args[0]) == 3
    assert exit_args[0][0] is expected_type
    primary = exit_args[0][1]
    assert type(primary) is expected_type and cast(BaseException, primary).args == (
        message,
    )
    assert exit_args[0][2] is not None
    assert type(caught.value) is expected_type
    assert caught.value.args == (message,)
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert not getattr(caught.value, "__notes__", ())


def test_removal_cleanup_and_cancellation_precedence_primary_cancel_exit_fault() -> (
    None
):
    from uuid import UUID

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    requested_id = SavedSearchId(UUID(int=1))
    events: list[str] = []
    actual_primary_faults: list[asyncio.CancelledError] = []
    actual_exit_faults: list[RuntimeError] = []
    exit_args: list[tuple[object, ...]] = []
    primary = asyncio.CancelledError("synthetic primary cancellation diagnostic")
    primary.add_note("synthetic primary note")
    cleanup = RuntimeError("synthetic ordinary cleanup fault")
    cleanup.add_note("synthetic cleanup note")

    class EmptyRecorder:
        """Successful synthetic entry; no resource or protected port."""

        def acquire(self) -> EmptyRecorder:
            events.append("factory")
            return self

        async def __aenter__(self) -> EmptyRecorder:
            events.append("enter")
            return self

        @property
        def required_legal_versions(self) -> object:
            events.append("legal")
            actual_primary_faults.append(primary)
            raise primary from RuntimeError("synthetic primary cause")

        async def __aexit__(self, *args: object) -> None:
            events.append("exit")
            exit_args.append(args)
            actual_exit_faults.append(cleanup)
            raise cleanup from RuntimeError("synthetic cleanup cause")

    probe = EmptyRecorder()
    service = SavedSearchRemovalService(cast(SavedSearchRemovalFactory, probe.acquire))
    with pytest.raises(BaseException) as caught:
        asyncio.run(
            service.remove_saved_search(actor=actor, saved_search_id=requested_id)
        )
    assert events == ["factory", "enter", "legal", "exit"]
    assert len(actual_primary_faults) == 1 and actual_primary_faults[0] is primary
    assert len(actual_exit_faults) == 1 and actual_exit_faults[0] is cleanup
    assert len(exit_args) == 1 and len(exit_args[0]) == 3
    assert exit_args[0][0] is asyncio.CancelledError and exit_args[0][1] is primary
    assert exit_args[0][2] is not None
    assert caught.value is primary
    assert (
        caught.value.args,
        tuple(getattr(caught.value, "__notes__", ())),
        caught.value.__cause__ is None,
        caught.value.__context__ is None,
    ) == ((), (), True, True)


def test_removal_cleanup_and_cancellation_precedence_cleanup_cancel() -> None:
    from uuid import UUID

    from marketplace.identity.application.ports import UnregisteredUserError
    from marketplace.identity.domain.legal import RequiredLegalVersions

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    requested_id = SavedSearchId(UUID(int=1))
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    events: list[str] = []
    actual_exit_faults: list[asyncio.CancelledError] = []
    exit_args: list[tuple[object, ...]] = []
    cleanup = asyncio.CancelledError("synthetic cleanup cancellation diagnostic")
    cleanup.add_note("synthetic cleanup cancellation note")

    class EmptyRecorder:
        """Successful synthetic entry and unregistered response; no resource."""

        def acquire(self) -> EmptyRecorder:
            events.append("factory")
            return self

        async def __aenter__(self) -> EmptyRecorder:
            events.append("enter")
            return self

        @property
        def required_legal_versions(self) -> RequiredLegalVersions:
            events.append("legal")
            return versions

        @property
        def identity_lookup(self) -> EmptyRecorder:
            events.append("identity-port")
            return self

        async def get_by_telegram_user_id(self, lookup: TelegramUserId) -> None:
            assert lookup == actor.telegram_user_id
            events.append("identity")
            return None

        async def __aexit__(self, *args: object) -> None:
            events.append("exit")
            exit_args.append(args)
            actual_exit_faults.append(cleanup)
            raise cleanup from RuntimeError("synthetic cleanup cause")

    probe = EmptyRecorder()
    service = SavedSearchRemovalService(cast(SavedSearchRemovalFactory, probe.acquire))
    with pytest.raises(BaseException) as caught:
        asyncio.run(
            service.remove_saved_search(actor=actor, saved_search_id=requested_id)
        )
    assert events == ["factory", "enter", "legal", "identity-port", "identity", "exit"]
    assert len(actual_exit_faults) == 1 and actual_exit_faults[0] is cleanup
    assert len(exit_args) == 1 and len(exit_args[0]) == 3
    assert exit_args[0][0] is UnregisteredUserError
    primary = exit_args[0][1]
    assert type(primary) is UnregisteredUserError and primary.args == (
        "Actor is not registered",
    )
    assert exit_args[0][2] is not None
    assert caught.value is cleanup
    assert (
        caught.value.args,
        tuple(getattr(caught.value, "__notes__", ())),
        caught.value.__cause__ is None,
        caught.value.__context__ is None,
    ) == ((), (), True, True)


def test_removal_cleanup_and_cancellation_precedence_both_cancel() -> None:
    from uuid import UUID

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    requested_id = SavedSearchId(UUID(int=1))
    events: list[str] = []
    actual_primary_faults: list[asyncio.CancelledError] = []
    actual_exit_faults: list[asyncio.CancelledError] = []
    exit_args: list[tuple[object, ...]] = []
    primary = asyncio.CancelledError("synthetic original cancellation diagnostic")
    primary.add_note("synthetic original cancellation note")
    cleanup = asyncio.CancelledError(
        "synthetic independent cleanup cancellation diagnostic"
    )
    cleanup.add_note("synthetic independent cleanup cancellation note")
    assert primary is not cleanup

    class EmptyRecorder:
        """Successful synthetic entry; no resource or protected port."""

        def acquire(self) -> EmptyRecorder:
            events.append("factory")
            return self

        async def __aenter__(self) -> EmptyRecorder:
            events.append("enter")
            return self

        @property
        def required_legal_versions(self) -> object:
            events.append("legal")
            actual_primary_faults.append(primary)
            raise primary from RuntimeError("synthetic primary cause")

        async def __aexit__(self, *args: object) -> None:
            events.append("exit")
            exit_args.append(args)
            actual_exit_faults.append(cleanup)
            raise cleanup from RuntimeError("synthetic cleanup cause")

    probe = EmptyRecorder()
    service = SavedSearchRemovalService(cast(SavedSearchRemovalFactory, probe.acquire))
    with pytest.raises(BaseException) as caught:
        asyncio.run(
            service.remove_saved_search(actor=actor, saved_search_id=requested_id)
        )
    assert events == ["factory", "enter", "legal", "exit"]
    assert len(actual_primary_faults) == 1 and actual_primary_faults[0] is primary
    assert len(actual_exit_faults) == 1 and actual_exit_faults[0] is cleanup
    assert len(exit_args) == 1 and len(exit_args[0]) == 3
    assert exit_args[0][0] is asyncio.CancelledError and exit_args[0][1] is primary
    assert exit_args[0][2] is not None
    assert caught.value is primary
    assert (
        caught.value.args,
        tuple(getattr(caught.value, "__notes__", ())),
        caught.value.__cause__ is None,
        caught.value.__context__ is None,
    ) == ((), (), True, True)


@pytest.mark.parametrize("ack", ["none", "false", "true", "zero", "text", "truthiness"])
def test_removal_exit_ack_controls_completion_existing_ordinary_failure(
    ack: str,
) -> None:
    from uuid import UUID

    from marketplace.identity.application.ports import UnregisteredUserError
    from marketplace.identity.domain.legal import RequiredLegalVersions

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    requested_id = SavedSearchId(UUID(int=1))
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    events: list[str] = []
    actual_returns: list[object] = []
    exit_args: list[tuple[object, ...]] = []
    truthiness_calls: list[None] = []

    class TruthinessProbe:
        def __bool__(self) -> bool:
            truthiness_calls.append(None)
            return True

    marker: object = {
        "none": None,
        "false": False,
        "true": True,
        "zero": 0,
        "text": "synthetic suppression attempt",
        "truthiness": TruthinessProbe(),
    }[ack]

    class EmptyRecorder:
        """Successful synthetic entry and unregistered response; no resource."""

        def acquire(self) -> EmptyRecorder:
            events.append("factory")
            return self

        async def __aenter__(self) -> EmptyRecorder:
            events.append("enter")
            return self

        @property
        def required_legal_versions(self) -> RequiredLegalVersions:
            events.append("legal")
            return versions

        @property
        def identity_lookup(self) -> EmptyRecorder:
            events.append("identity-port")
            return self

        async def get_by_telegram_user_id(self, lookup: TelegramUserId) -> None:
            assert lookup == actor.telegram_user_id
            events.append("identity")
            return None

        async def __aexit__(self, *args: object) -> object:
            events.append("exit")
            exit_args.append(args)
            actual_returns.append(marker)
            return marker

    probe = EmptyRecorder()
    service = SavedSearchRemovalService(cast(SavedSearchRemovalFactory, probe.acquire))
    with pytest.raises(Exception) as caught:
        asyncio.run(
            service.remove_saved_search(actor=actor, saved_search_id=requested_id)
        )
    assert events == ["factory", "enter", "legal", "identity-port", "identity", "exit"]
    assert len(actual_returns) == 1 and actual_returns[0] is marker
    assert len(exit_args) == 1 and len(exit_args[0]) == 3
    assert exit_args[0][0] is UnregisteredUserError
    primary = exit_args[0][1]
    assert type(primary) is UnregisteredUserError and primary.args == (
        "Actor is not registered",
    )
    assert exit_args[0][2] is not None
    assert truthiness_calls == []
    assert type(caught.value) is UnregisteredUserError
    assert caught.value.args == ("Actor is not registered",)
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert not getattr(caught.value, "__notes__", ())


@pytest.mark.parametrize("ack", ["false", "true", "zero", "text", "truthiness"])
def test_removal_exit_ack_controls_completion_existing_cancellation(ack: str) -> None:
    from uuid import UUID

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    requested_id = SavedSearchId(UUID(int=1))
    events: list[str] = []
    actual_returns: list[object] = []
    actual_primary_faults: list[asyncio.CancelledError] = []
    exit_args: list[tuple[object, ...]] = []
    truthiness_calls: list[None] = []
    equality_calls: list[object] = []
    primary = asyncio.CancelledError("synthetic original cancellation diagnostic")
    primary.add_note("synthetic original cancellation note")

    class AckProbe:
        def __bool__(self) -> bool:
            truthiness_calls.append(None)
            return True

        def __eq__(self, value: object) -> bool:
            equality_calls.append(value)
            return True

    marker: object = {
        "false": False,
        "true": True,
        "zero": 0,
        "text": "synthetic suppression attempt",
        "truthiness": AckProbe(),
    }[ack]

    class EmptyRecorder:
        """Successful synthetic entry; no resource or protected port."""

        def acquire(self) -> EmptyRecorder:
            events.append("factory")
            return self

        async def __aenter__(self) -> EmptyRecorder:
            events.append("enter")
            return self

        @property
        def required_legal_versions(self) -> object:
            events.append("legal")
            actual_primary_faults.append(primary)
            raise primary from RuntimeError("synthetic primary cause")

        async def __aexit__(self, *args: object) -> object:
            events.append("exit")
            exit_args.append(args)
            actual_returns.append(marker)
            return marker

    probe = EmptyRecorder()
    service = SavedSearchRemovalService(cast(SavedSearchRemovalFactory, probe.acquire))
    with pytest.raises(BaseException) as caught:
        asyncio.run(
            service.remove_saved_search(actor=actor, saved_search_id=requested_id)
        )
    assert events == ["factory", "enter", "legal", "exit"]
    assert len(actual_primary_faults) == 1 and actual_primary_faults[0] is primary
    assert len(actual_returns) == 1 and actual_returns[0] is marker
    assert len(exit_args) == 1 and len(exit_args[0]) == 3
    assert exit_args[0][0] is asyncio.CancelledError and exit_args[0][1] is primary
    assert exit_args[0][2] is not None
    assert truthiness_calls == [] and equality_calls == []
    assert caught.value is primary
    assert (
        caught.value.args,
        tuple(getattr(caught.value, "__notes__", ())),
        caught.value.__cause__ is None,
        caught.value.__context__ is None,
    ) == ((), (), True, True)


@pytest.mark.parametrize(
    "value", ["false", "true", "integer", "text", "lookalike", "none"]
)
def test_exit_ack_identity_predicate(value: str) -> None:
    from marketplace.discovery.application import saved_search_removal
    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchUnavailableError,
    )

    truthiness_calls: list[None] = []
    equality_calls: list[object] = []

    class AckProbe:
        def __bool__(self) -> bool:
            truthiness_calls.append(None)
            return False

        def __eq__(self, value: object) -> bool:
            equality_calls.append(value)
            return True

    ack: object = {
        "false": False,
        "true": True,
        "integer": 0,
        "text": "None",
        "lookalike": AckProbe(),
        "none": None,
    }[value]
    # Pure local value validation only; no transaction, completion or storage.
    if value == "none":
        assert saved_search_removal._validate_exit_ack(ack) is None
    else:
        with pytest.raises(SavedSearchUnavailableError) as caught:
            saved_search_removal._validate_exit_ack(ack)
        assert type(caught.value) is SavedSearchUnavailableError
        assert caught.value.args == ("Saved search operation unavailable",)
        assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert truthiness_calls == [] and equality_calls == []


@pytest.mark.parametrize("valid_exit", [False, True])
def test_removal_exit_ack_controls_completion_normal_exit_validation(
    valid_exit: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime, timedelta
    from uuid import UUID

    from marketplace.discovery.application import saved_search_removal
    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchRemovalCommitAck,
        SavedSearchRemovalStageAck,
        SavedSearchUnavailableError,
    )
    from marketplace.discovery.domain.criteria import KeywordFilter
    from marketplace.discovery.domain.saved_search import (
        SavedSearch,
        SavedSearchCriteria,
    )
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    owner = UserId(UUID(int=2))
    requested_id = SavedSearchId(UUID(int=1))
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, when
        ),
    )
    original = SavedSearch.create(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=SavedSearchCriteria(keyword=KeywordFilter("fixture")),
        created_at=when,
    )
    removed_at = when + timedelta(seconds=1)
    expected = original.remove(owner_user_id=owner, removed_at=removed_at)
    events: list[str] = []
    stage_requests: list[tuple[SavedSearch, SavedSearch]] = []
    commit_requests: list[None] = []
    stage_validations: list[object] = []
    commit_validations: list[object] = []
    exit_args: list[tuple[object, ...]] = []
    exit_returns: list[object] = []
    exit_validations: list[object] = []
    truthiness_calls: list[None] = []
    equality_calls: list[object] = []

    class AckProbe:
        def __bool__(self) -> bool:
            truthiness_calls.append(None)
            return True

        def __eq__(self, value: object) -> bool:
            equality_calls.append(value)
            return True

    marker: object = None if valid_exit else AckProbe()
    real_stage = saved_search_removal._validate_stage_ack
    real_commit = saved_search_removal._validate_commit_ack
    real_exit = saved_search_removal._validate_exit_ack

    def observe_stage(ack: object) -> None:
        real_stage(ack)
        stage_validations.append(ack)
        events.append("validated-stage-marker")

    def observe_commit(ack: object) -> None:
        real_commit(ack)
        commit_validations.append(ack)
        events.append("validated-commit-marker")

    def observe_exit(ack: object) -> None:
        exit_validations.append(ack)
        events.append("validate-exit-marker")
        real_exit(ack)

    def clock() -> datetime:
        events.append("clock")
        return removed_at

    monkeypatch.setattr(saved_search_removal, "_validate_stage_ack", observe_stage)
    monkeypatch.setattr(saved_search_removal, "_validate_commit_ack", observe_commit)
    monkeypatch.setattr(saved_search_removal, "_validate_exit_ack", observe_exit)

    class NonPublishingRecorder:
        """Local authorized request markers only, no storage or actual committed receipt."""

        def acquire(self) -> NonPublishingRecorder:
            events.append("factory")
            return self

        async def __aenter__(self) -> NonPublishingRecorder:
            events.append("enter")
            return self

        async def __aexit__(self, *args: object) -> object:
            events.append("exit")
            exit_args.append(args)
            exit_returns.append(marker)
            return marker

        @property
        def required_legal_versions(self) -> RequiredLegalVersions:
            events.append("legal")
            return versions

        @property
        def identity_lookup(self) -> NonPublishingRecorder:
            events.append("identity-port")
            return self

        async def get_by_telegram_user_id(
            self, lookup: TelegramUserId
        ) -> RegisteredUser:
            assert lookup == actor.telegram_user_id
            events.append("identity")
            return user

        @property
        def removal_access_policy(self) -> NonPublishingRecorder:
            events.append("permission-port")
            return self

        async def can_remove_saved_searches(self, observed_owner: UserId) -> bool:
            assert observed_owner == owner
            events.append("permission")
            return True

        @property
        def saved_searches(self) -> NonPublishingRecorder:
            events.append("target-port")
            return self

        async def get_by_id(self, lookup: SavedSearchId) -> SavedSearch:
            assert lookup == requested_id
            events.append("target")
            return original

        async def stage_removal(
            self, observed: SavedSearch, replacement: SavedSearch
        ) -> SavedSearchRemovalStageAck:
            events.append("stage")
            stage_requests.append((observed, replacement))
            return SavedSearchRemovalStageAck.STAGED

        async def commit(self) -> SavedSearchRemovalCommitAck:
            events.append("commit")
            commit_requests.append(None)
            # Controlled local marker only, not a persisted outcome or receipt.
            return SavedSearchRemovalCommitAck.COMMITTED

    probe = NonPublishingRecorder()
    service = SavedSearchRemovalService(
        cast(SavedSearchRemovalFactory, probe.acquire), clock=clock
    )
    result: object = None
    observed_failure: SavedSearchUnavailableError | None = None
    if valid_exit:
        try:
            result = asyncio.run(
                service.remove_saved_search(actor=actor, saved_search_id=requested_id)
            )
        except SavedSearchUnavailableError as failure:
            observed_failure = failure
            assert failure.args == ("Saved search operation unavailable",)
            assert failure.__cause__ is None and failure.__context__ is None
    else:
        with pytest.raises(SavedSearchUnavailableError) as caught:
            asyncio.run(
                service.remove_saved_search(actor=actor, saved_search_id=requested_id)
            )
        assert caught.value.args == ("Saved search operation unavailable",)
        assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert stage_requests == [(original, expected)] and stage_requests[0][0] is original
    assert (
        len(stage_validations) == 1
        and stage_validations[0] is SavedSearchRemovalStageAck.STAGED
    )
    assert commit_requests == [None]
    assert (
        len(commit_validations) == 1
        and commit_validations[0] is SavedSearchRemovalCommitAck.COMMITTED
    )
    prior = [
        "factory",
        "enter",
        "legal",
        "identity-port",
        "identity",
        "permission-port",
        "permission",
        "target-port",
        "target",
        "clock",
        "stage",
        "validated-stage-marker",
        "commit",
        "validated-commit-marker",
    ]
    assert events[: len(prior)] == prior and events.count("exit") == 1
    assert len(exit_returns) == 1 and exit_returns[0] is marker
    assert truthiness_calls == [] and equality_calls == []
    assert not original.is_removed and original.updated_at == when
    assert exit_args == [(None, None, None)]
    assert len(exit_validations) == 1 and exit_validations[0] is marker
    assert events == [*prior, "exit", "validate-exit-marker"]
    if valid_exit:
        assert result is True, (result, observed_failure, events, exit_validations)


@pytest.mark.parametrize("cancel_cleanup", [False, True])
def test_removal_exit_ack_controls_completion_normal_exit_fault(
    cancel_cleanup: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime, timedelta
    from uuid import UUID

    from marketplace.discovery.application import saved_search_removal
    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchRemovalCommitAck,
        SavedSearchRemovalStageAck,
        SavedSearchUnavailableError,
    )
    from marketplace.discovery.domain.criteria import KeywordFilter
    from marketplace.discovery.domain.saved_search import (
        SavedSearch,
        SavedSearchCriteria,
    )
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    owner = UserId(UUID(int=2))
    requested_id = SavedSearchId(UUID(int=1))
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, when
        ),
    )
    original = SavedSearch.create(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=SavedSearchCriteria(keyword=KeywordFilter("fixture")),
        created_at=when,
    )
    removed_at = when + timedelta(seconds=1)
    expected = original.remove(owner_user_id=owner, removed_at=removed_at)
    fault: BaseException = (
        asyncio.CancelledError("synthetic normal cleanup cancellation diagnostic")
        if cancel_cleanup
        else RuntimeError("synthetic normal cleanup ordinary diagnostic")
    )
    fault.add_note("synthetic normal cleanup note")
    events: list[str] = []
    stage_requests: list[tuple[SavedSearch, SavedSearch]] = []
    commit_requests: list[None] = []
    stage_validations: list[object] = []
    commit_validations: list[object] = []
    exit_args: list[tuple[object, ...]] = []
    exit_faults: list[BaseException] = []
    exit_validations: list[object] = []
    real_stage = saved_search_removal._validate_stage_ack
    real_commit = saved_search_removal._validate_commit_ack
    real_exit = saved_search_removal._validate_exit_ack

    def observe_stage(ack: object) -> None:
        real_stage(ack)
        stage_validations.append(ack)
        events.append("validated-stage-marker")

    def observe_commit(ack: object) -> None:
        real_commit(ack)
        commit_validations.append(ack)
        events.append("validated-commit-marker")

    def observe_exit(ack: object) -> None:
        exit_validations.append(ack)
        events.append("unexpected-exit-validation")
        real_exit(ack)

    def clock() -> datetime:
        events.append("clock")
        return removed_at

    monkeypatch.setattr(saved_search_removal, "_validate_stage_ack", observe_stage)
    monkeypatch.setattr(saved_search_removal, "_validate_commit_ack", observe_commit)
    monkeypatch.setattr(saved_search_removal, "_validate_exit_ack", observe_exit)

    class NonPublishingRecorder:
        """Local authorized request markers only, no storage or actual committed receipt."""

        def acquire(self) -> NonPublishingRecorder:
            events.append("factory")
            return self

        async def __aenter__(self) -> NonPublishingRecorder:
            events.append("enter")
            return self

        async def __aexit__(self, *args: object) -> None:
            events.append("exit")
            exit_args.append(args)
            exit_faults.append(fault)
            raise fault from RuntimeError("synthetic cleanup cause")

        @property
        def required_legal_versions(self) -> RequiredLegalVersions:
            events.append("legal")
            return versions

        @property
        def identity_lookup(self) -> NonPublishingRecorder:
            events.append("identity-port")
            return self

        async def get_by_telegram_user_id(
            self, lookup: TelegramUserId
        ) -> RegisteredUser:
            assert lookup == actor.telegram_user_id
            events.append("identity")
            return user

        @property
        def removal_access_policy(self) -> NonPublishingRecorder:
            events.append("permission-port")
            return self

        async def can_remove_saved_searches(self, observed_owner: UserId) -> bool:
            assert observed_owner == owner
            events.append("permission")
            return True

        @property
        def saved_searches(self) -> NonPublishingRecorder:
            events.append("target-port")
            return self

        async def get_by_id(self, lookup: SavedSearchId) -> SavedSearch:
            assert lookup == requested_id
            events.append("target")
            return original

        async def stage_removal(
            self, observed: SavedSearch, replacement: SavedSearch
        ) -> SavedSearchRemovalStageAck:
            events.append("stage")
            stage_requests.append((observed, replacement))
            return SavedSearchRemovalStageAck.STAGED

        async def commit(self) -> SavedSearchRemovalCommitAck:
            events.append("commit")
            commit_requests.append(None)
            return SavedSearchRemovalCommitAck.COMMITTED

    probe = NonPublishingRecorder()
    service = SavedSearchRemovalService(
        cast(SavedSearchRemovalFactory, probe.acquire), clock=clock
    )
    with pytest.raises(BaseException) as caught:
        asyncio.run(
            service.remove_saved_search(actor=actor, saved_search_id=requested_id)
        )
    assert stage_requests == [(original, expected)] and stage_requests[0][0] is original
    assert (
        len(stage_validations) == 1
        and stage_validations[0] is SavedSearchRemovalStageAck.STAGED
    )
    assert commit_requests == [None]
    assert (
        len(commit_validations) == 1
        and commit_validations[0] is SavedSearchRemovalCommitAck.COMMITTED
    )
    assert events == [
        "factory",
        "enter",
        "legal",
        "identity-port",
        "identity",
        "permission-port",
        "permission",
        "target-port",
        "target",
        "clock",
        "stage",
        "validated-stage-marker",
        "commit",
        "validated-commit-marker",
        "exit",
    ]
    assert exit_args == [(None, None, None)]
    assert len(exit_faults) == 1 and exit_faults[0] is fault and exit_validations == []
    assert not original.is_removed and original.updated_at == when
    if cancel_cleanup:
        assert caught.value is fault
        assert caught.value.args == ()
    else:
        assert type(caught.value) is SavedSearchUnavailableError
        assert caught.value.args == ("Saved search operation unavailable",)
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert not getattr(caught.value, "__notes__", ())


@pytest.mark.parametrize("marker_kind", ["true", "dispatch-probe"])
def test_removal_preserves_test_local_base_exception_without_ack_dispatch(
    marker_kind: str,
) -> None:
    from uuid import UUID

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    requested_id = SavedSearchId(UUID(int=1))
    events: list[str] = []
    actual_faults: list[BaseException] = []
    exit_args: list[tuple[object, ...]] = []
    actual_markers: list[object] = []
    truthiness_calls: list[None] = []
    equality_calls: list[object] = []

    class LocalPrimary(BaseException):
        """Harmless test-local primary, not actual process control."""

    class CleanupMarker:
        def __bool__(self) -> bool:
            truthiness_calls.append(None)
            return True

        def __eq__(self, value: object) -> bool:
            equality_calls.append(value)
            return True

    primary = LocalPrimary()
    marker: object = True if marker_kind == "true" else CleanupMarker()

    class EmptyRecorder:
        """Successful synthetic entry; no resource or protected port."""

        def acquire(self) -> EmptyRecorder:
            events.append("factory")
            return self

        async def __aenter__(self) -> EmptyRecorder:
            events.append("enter")
            return self

        @property
        def required_legal_versions(self) -> object:
            events.append("legal")
            actual_faults.append(primary)
            raise primary

        async def __aexit__(self, *args: object) -> object:
            events.append("exit")
            exit_args.append(args)
            actual_markers.append(marker)
            return marker

    probe = EmptyRecorder()
    service = SavedSearchRemovalService(cast(SavedSearchRemovalFactory, probe.acquire))
    with pytest.raises(BaseException) as caught:
        asyncio.run(
            service.remove_saved_search(actor=actor, saved_search_id=requested_id)
        )
    assert events == ["factory", "enter", "legal", "exit"]
    assert len(actual_faults) == 1 and actual_faults[0] is primary
    assert len(exit_args) == 1 and len(exit_args[0]) == 3
    assert exit_args[0][0] is LocalPrimary and exit_args[0][1] is primary
    assert exit_args[0][2] is not None
    assert len(actual_markers) == 1 and actual_markers[0] is marker
    assert truthiness_calls == [] and equality_calls == []
    assert caught.value is primary


@pytest.mark.parametrize("matching", [True, False])
def test_removal_owner_classification_detached_metadata(matching: bool) -> None:
    from uuid import UUID

    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchNotFoundError,
    )
    from marketplace.discovery.application.saved_search_removal import (
        _require_removal_owner,
    )
    from marketplace.discovery.application.saved_search_validation import (
        validate_user_id,
    )
    from marketplace.identity.domain.values import UserId

    # Detached scalar identifiers only: no represented accounts, records,
    # sessions, retrieval, authority decisions, or resource operations.
    first = validate_user_id(UserId(UUID(int=1)))
    second = validate_user_id(UserId(UUID(int=1 if matching else 2)))
    assert (first == second) is matching
    if matching:
        assert _require_removal_owner(first, second) is None
    else:
        with pytest.raises(SavedSearchNotFoundError) as caught:
            _require_removal_owner(first, second)
        assert type(caught.value) is SavedSearchNotFoundError
        assert caught.value.args == ("Saved search not found",)
        assert caught.value.__cause__ is None and caught.value.__context__ is None
        assert not getattr(caught.value, "__notes__", ())


def test_removal_owner_classifier_denial_is_propagated_without_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime
    from uuid import UUID

    from marketplace.discovery.application import saved_search_removal
    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchNotFoundError,
        raise_sanitized,
    )
    from marketplace.discovery.domain.saved_search import SavedSearch
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    owner = UserId(UUID(int=2))
    requested_id = SavedSearchId(UUID(int=1))
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, when
        ),
    )
    # Only genuinely matching synthetic own ID/owner metadata, no content.
    own_metadata = _incomplete_value(
        SavedSearch, saved_search_id=requested_id, owner_user_id=owner
    )
    events: list[str] = []
    actual_metadata: list[tuple[object, SavedSearchId]] = []
    actual_classifier: list[tuple[UserId, UserId]] = []
    actual_denials: list[SavedSearchNotFoundError] = []
    exit_args: list[tuple[object, ...]] = []
    real_metadata = saved_search_removal.validate_record_identity_and_owner
    real_classifier = saved_search_removal._require_removal_owner

    def observe_metadata(raw: object, target_id: SavedSearchId) -> UserId:
        actual_metadata.append((raw, target_id))
        events.append("metadata")
        return real_metadata(raw, target_id)

    def inject_local_denial(observed_actor: UserId, observed_owner: UserId) -> None:
        # The real pure predicate must first succeed on genuinely equal local
        # metadata; this test injects denial only and never grants authority.
        real_classifier(observed_actor, observed_owner)
        actual_classifier.append((observed_actor, observed_owner))
        events.append("classifier-denial")
        denial = SavedSearchNotFoundError("Saved search not found")
        actual_denials.append(denial)
        raise_sanitized(denial)

    def forbidden_content(*_: object) -> SavedSearch:
        events.append("unexpected-content-validation")
        raise AssertionError("Synthetic fixture contains no content")

    def forbidden_clock() -> datetime:
        events.append("unexpected-clock")
        raise AssertionError("Classifier denial must stop preparation")

    monkeypatch.setattr(
        saved_search_removal, "validate_record_identity_and_owner", observe_metadata
    )
    monkeypatch.setattr(
        saved_search_removal, "_require_removal_owner", inject_local_denial
    )
    monkeypatch.setattr(
        saved_search_removal, "validate_stored_record", forbidden_content
    )

    class MetadataOnlyRecorder:
        """Only matching own synthetic metadata; no content, stage, write or commit."""

        def acquire(self) -> MetadataOnlyRecorder:
            events.append("factory")
            return self

        async def __aenter__(self) -> MetadataOnlyRecorder:
            events.append("enter")
            return self

        async def __aexit__(self, *args: object) -> None:
            events.append("exit")
            exit_args.append(args)

        @property
        def required_legal_versions(self) -> RequiredLegalVersions:
            events.append("legal")
            return versions

        @property
        def identity_lookup(self) -> MetadataOnlyRecorder:
            events.append("identity-port")
            return self

        async def get_by_telegram_user_id(
            self, lookup: TelegramUserId
        ) -> RegisteredUser:
            assert lookup == actor.telegram_user_id
            events.append("identity")
            return user

        @property
        def removal_access_policy(self) -> MetadataOnlyRecorder:
            events.append("permission-port")
            return self

        async def can_remove_saved_searches(self, observed_owner: UserId) -> bool:
            assert observed_owner == owner
            events.append("permission")
            return True

        @property
        def saved_searches(self) -> MetadataOnlyRecorder:
            events.append("target-port")
            return self

        async def get_by_id(self, lookup: SavedSearchId) -> SavedSearch:
            assert lookup == requested_id
            events.append("own-metadata")
            return own_metadata

    probe = MetadataOnlyRecorder()
    service = SavedSearchRemovalService(
        cast(SavedSearchRemovalFactory, probe.acquire), clock=forbidden_clock
    )
    with pytest.raises(Exception) as caught:
        asyncio.run(
            service.remove_saved_search(actor=actor, saved_search_id=requested_id)
        )
    assert events == [
        "factory",
        "enter",
        "legal",
        "identity-port",
        "identity",
        "permission-port",
        "permission",
        "target-port",
        "own-metadata",
        "metadata",
        "classifier-denial",
        "exit",
    ]
    assert len(actual_metadata) == 1
    assert (
        actual_metadata[0][0] is own_metadata and actual_metadata[0][1] == requested_id
    )
    assert actual_classifier == [(owner, owner)]
    assert len(actual_denials) == 1
    assert len(exit_args) == 1 and exit_args[0][0] is SavedSearchNotFoundError
    assert exit_args[0][1] is actual_denials[0] and exit_args[0][2] is not None
    assert type(caught.value) is SavedSearchNotFoundError
    assert caught.value.args == ("Saved search not found",)
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert not getattr(caught.value, "__notes__", ())


@pytest.mark.parametrize("kind", ["telegram", "owner", "target"])
@pytest.mark.parametrize(
    "case", ["equal", "unequal", "absent", "raw", "malformed-wrapper"]
)
def test_removal_binding_metadata_validation(kind: str, case: str) -> None:
    from uuid import UUID

    from marketplace.discovery.application.saved_search_boundary_checks import (
        validate_telegram_user_id,
    )
    from marketplace.discovery.application.saved_search_validation import (
        validate_saved_search_id,
        validate_user_id,
    )
    from marketplace.identity.domain.values import UserId

    # Detached scalar wrappers only; no accounts, sessions, record objects or access.
    if kind == "telegram":
        validator = validate_telegram_user_id
        wrapper = TelegramUserId
        first_raw, second_raw, malformed_raw = 1, 2, False
    elif kind == "owner":
        validator = validate_user_id
        wrapper = UserId
        first_raw, second_raw, malformed_raw = UUID(int=1), UUID(int=2), "not-uuid"
    else:
        validator = validate_saved_search_id
        wrapper = SavedSearchId
        first_raw, second_raw, malformed_raw = UUID(int=1), UUID(int=2), "not-uuid"

    def wrap(value: int | UUID) -> TelegramUserId | UserId | SavedSearchId:
        if kind == "telegram":
            assert type(value) is int
            return TelegramUserId(value)
        assert type(value) is UUID
        return UserId(value) if kind == "owner" else SavedSearchId(value)

    first = validator(wrap(first_raw))
    if case in {"equal", "unequal"}:
        second = validator(wrap(first_raw if case == "equal" else second_raw))
        assert (first == second) is (case == "equal")
        return
    invalid: object
    if case == "absent":
        invalid = None
    elif case == "raw":
        invalid = first_raw
    else:
        invalid = _incomplete_value(wrapper, value=malformed_raw)
    with pytest.raises(SavedSearchValidationError):
        validator(invalid)


@pytest.mark.parametrize(
    "case",
    [
        "match",
        "missing-observed-owner",
        "unequal-owner",
        "malformed-owner",
        "malformed-expected-owner",
        "missing-permission",
        "denied-permission",
        "nonboolean-permission",
    ],
)
def test_stage_binding_metadata_rejection(case: str) -> None:
    from pathlib import Path
    from runpy import run_path
    from uuid import UUID

    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchAccessDeniedError,
    )
    from marketplace.identity.domain.values import UserId

    # Detached scalar metadata only, not a represented account or transaction.
    expected: object = UserId(UUID(int=1))
    observed: object = UserId(UUID(int=1))
    permission: object = True
    if case == "missing-observed-owner":
        observed = None
    elif case == "unequal-owner":
        observed = UserId(UUID(int=2))
    elif case == "malformed-owner":
        observed = _incomplete_value(UserId, value="invalid")
    elif case == "malformed-expected-owner":
        expected = _incomplete_value(UserId, value="invalid")
    elif case == "missing-permission":
        permission = None
    elif case == "denied-permission":
        permission = False
    elif case == "nonboolean-permission":
        permission = 1
    validate_binding = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "_validate_observed_owner_binding"
    ]
    if case == "match":
        assert validate_binding(expected, observed, permission) is None
    else:
        with pytest.raises(SavedSearchAccessDeniedError) as caught:
            validate_binding(expected, observed, permission)
        assert type(caught.value) is SavedSearchAccessDeniedError


@pytest.mark.parametrize(
    "case",
    [
        "matching-id",
        "different-requested-id",
        "malformed-expected-id",
        "missing-metadata-id",
        "malformed-metadata-owner",
        "missing-metadata-owner",
    ],
)
def test_removal_target_and_replacement_identity_guards(case: str) -> None:
    from uuid import UUID

    from marketplace.discovery.application.saved_search_validation import (
        validate_record_identity_and_owner,
    )
    from marketplace.discovery.domain.saved_search import SavedSearch
    from marketplace.identity.domain.values import UserId

    # Only detached metadata slots, no record content or resource access.
    # This exercises the shared ID/owner metadata validator, not yet the
    # replacement pair's separately required pure identity classification.
    owner = UserId(UUID(int=1))
    target_id = SavedSearchId(UUID(int=2))
    requested: object = target_id
    metadata = {"saved_search_id": target_id, "owner_user_id": owner}
    if case == "different-requested-id":
        requested = SavedSearchId(UUID(int=3))
    elif case == "malformed-expected-id":
        requested = _incomplete_value(SavedSearchId, value="not-uuid")
    elif case == "missing-metadata-id":
        del metadata["saved_search_id"]
    elif case == "malformed-metadata-owner":
        metadata["owner_user_id"] = _incomplete_value(UserId, value="not-uuid")
    elif case == "missing-metadata-owner":
        del metadata["owner_user_id"]
    detached_metadata = _incomplete_value(SavedSearch, **metadata)
    if case == "matching-id":
        assert validate_record_identity_and_owner(detached_metadata, requested) == owner
    else:
        with pytest.raises(SavedSearchValidationError):
            validate_record_identity_and_owner(detached_metadata, requested)


@pytest.mark.parametrize(
    ("create_allowed", "read_allowed", "removal_allowed", "profile", "admin"),
    [
        pytest.param(
            create,
            read,
            removal,
            "bare",
            "none",
            id=f"matrix-{int(create)}{int(read)}{int(removal)}",
        )
        for create in (False, True)
        for read in (False, True)
        for removal in (False, True)
    ]
    + [
        pytest.param(
            False,
            False,
            removal,
            profile,
            "none",
            id=f"profile-{profile}-{int(removal)}",
        )
        for removal in (False, True)
        for profile in (
            "contact",
            "grant-only",
            "grant-contact",
            "withdraw-only",
            "withdraw-contact",
        )
    ]
    + [
        pytest.param(
            True, True, False, "grant-contact", admin, id=f"admin-{admin}-denied"
        )
        for admin in ("moderator", "supermoderator")
    ],
)
def test_removal_authorization_matrix(
    create_allowed: bool,
    read_allowed: bool,
    removal_allowed: bool,
    profile: str,
    admin: str,
) -> None:
    from datetime import UTC, datetime, timedelta
    from uuid import UUID

    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchAccessDeniedError,
        SavedSearchNotFoundError,
    )
    from marketplace.identity.domain.legal import (
        DirectContactDisclosureAction,
        DirectContactDisclosureRecord,
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.permissions import (
        ALL_ADMIN_PERMISSIONS,
        AdministrativeAccess,
        AdminPermission,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    owner = UserId(UUID(int=2))
    requested_id = SavedSearchId(UUID(int=1))
    disclosure: tuple[DirectContactDisclosureRecord, ...] = ()
    if profile.startswith(("grant", "withdraw")):
        disclosure = (
            DirectContactDisclosureRecord(
                DirectContactDisclosureAction.GRANTED, "disclosure-test", when
            ),
        )
    if profile.startswith("withdraw"):
        disclosure += (
            DirectContactDisclosureRecord(
                DirectContactDisclosureAction.WITHDRAWN,
                "disclosure-test",
                when + timedelta(seconds=1),
            ),
        )
    contact = profile == "contact" or profile.endswith("-contact")
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, when
        ),
        email="fixture@example.invalid" if contact else None,
        direct_contact_disclosure_history=disclosure,
    )
    administrative: AdministrativeAccess | None = None
    if admin == "moderator":
        administrative = AdministrativeAccess(
            owner, permissions=frozenset({AdminPermission.MODERATE_LISTINGS})
        )
    elif admin == "supermoderator":
        administrative = AdministrativeAccess(
            owner, is_super_moderator=True, permissions=ALL_ADMIN_PERMISSIONS
        )
    events: list[str] = []

    class DenialOnlyRecorder:
        """Own matching synthetic identity and absent target; no private record or store."""

        def acquire(self) -> DenialOnlyRecorder:
            events.append("factory")
            return self

        async def __aenter__(self) -> DenialOnlyRecorder:
            events.append("enter")
            return self

        async def __aexit__(self, *_: object) -> None:
            events.append("exit")

        @property
        def required_legal_versions(self) -> RequiredLegalVersions:
            events.append("legal")
            return versions

        @property
        def identity_lookup(self) -> DenialOnlyRecorder:
            events.append("identity-port")
            return self

        async def get_by_telegram_user_id(
            self, lookup: TelegramUserId
        ) -> RegisteredUser:
            assert lookup == actor.telegram_user_id
            events.append("identity")
            return user

        @property
        def access_policy(self) -> DenialOnlyRecorder:
            events.append("unexpected-create-read-policy")
            return self

        async def can_create_saved_search(self, observed_owner: UserId) -> bool:
            assert observed_owner == owner
            events.append("unexpected-create")
            return create_allowed

        async def can_read_saved_searches(self, observed_owner: UserId) -> bool:
            assert observed_owner == owner
            events.append("unexpected-read")
            return read_allowed

        @property
        def administrative_access(self) -> DenialOnlyRecorder:
            events.append("unexpected-admin-policy")
            return self

        async def get_by_user_id(
            self, observed_owner: UserId
        ) -> AdministrativeAccess | None:
            assert observed_owner == owner
            events.append("unexpected-admin-read")
            return administrative

        @property
        def removal_access_policy(self) -> DenialOnlyRecorder:
            events.append("removal-policy")
            return self

        async def can_remove_saved_searches(self, observed_owner: UserId) -> bool:
            assert observed_owner == owner
            events.append("removal-decision")
            return removal_allowed

        @property
        def saved_searches(self) -> DenialOnlyRecorder:
            events.append("target-port")
            return self

        async def get_by_id(self, lookup: SavedSearchId) -> None:
            assert lookup == requested_id
            events.append("absent-target")
            return None

    probe = DenialOnlyRecorder()
    service = SavedSearchRemovalService(cast(SavedSearchRemovalFactory, probe.acquire))
    expected_type = (
        SavedSearchNotFoundError if removal_allowed else SavedSearchAccessDeniedError
    )
    with pytest.raises(expected_type) as caught:
        asyncio.run(
            service.remove_saved_search(actor=actor, saved_search_id=requested_id)
        )
    expected = [
        "factory",
        "enter",
        "legal",
        "identity-port",
        "identity",
        "removal-policy",
        "removal-decision",
    ]
    if removal_allowed:
        expected.extend(["target-port", "absent-target"])
    assert events == [*expected, "exit"]
    assert type(caught.value) is expected_type
    assert caught.value.args == (
        "Saved search not found"
        if removal_allowed
        else "Saved search removal is denied",
    )
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert not getattr(caught.value, "__notes__", ())


@pytest.mark.parametrize(
    "case",
    [
        "match",
        "multiple",
        "absent",
        "unequal",
        "missing-returned",
        "missing-lookup",
        "malformed-returned",
        "malformed-lookup",
    ],
)
def test_stage_lookup_metadata_binding(case: str) -> None:
    from pathlib import Path
    from runpy import run_path

    # Detached metadata only: no represented identity or resource.
    count = {"multiple": 2, "absent": 0}.get(case, 1)
    returned: object = TelegramUserId(1234)
    lookup: object = TelegramUserId(1234)
    if case == "unequal":
        lookup = TelegramUserId(5678)
    elif case == "missing-returned":
        returned = None
    elif case == "missing-lookup":
        lookup = None
    elif case == "malformed-returned":
        returned = _incomplete_value(TelegramUserId, value="invalid")
    elif case == "malformed-lookup":
        lookup = _incomplete_value(TelegramUserId, value="invalid")
    matches = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "_observed_lookup_matches"
    ]
    assert matches(count, returned, lookup) is (case == "match")


@pytest.mark.parametrize(
    "case",
    [
        "match",
        "unequal-target",
        "missing-target",
        "malformed-target",
        "absent-observed-owner",
        "denied-permission",
        "malformed-permission",
    ],
)
def test_stage_target_owner_metadata_binding(case: str) -> None:
    from pathlib import Path
    from runpy import run_path
    from uuid import UUID

    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchAccessDeniedError,
    )
    from marketplace.identity.domain.values import UserId

    # Compose the actual extracted local owner check and existing pure
    # binding guard. No stage invocation, account or stored record.
    expected = UserId(UUID(int=1))
    target: object = expected
    observed: object = expected
    permission: object = True
    if case == "unequal-target":
        target = UserId(UUID(int=2))
    elif case == "missing-target":
        target = None
    elif case == "malformed-target":
        target = _incomplete_value(UserId, value="invalid")
    elif case == "absent-observed-owner":
        observed = None
    elif case == "denied-permission":
        permission = False
    elif case == "malformed-permission":
        permission = 1
    helpers = run_path(str(Path(__file__).with_name("in_memory.py")))
    selected_owner = helpers["_stage_observed_owner"](expected, target, observed)
    if case in {"unequal-target", "missing-target", "malformed-target"}:
        assert selected_owner is None
    else:
        assert selected_owner == observed
    validate = helpers["_validate_observed_owner_binding"]
    if case == "match":
        assert validate(expected, selected_owner, permission) is None
    else:
        with pytest.raises(SavedSearchAccessDeniedError):
            validate(expected, selected_owner, permission)


@pytest.mark.parametrize("role", ["registration", "target"])
@pytest.mark.parametrize("case", ["match", "unequal", "missing", "malformed"])
def test_current_binding_metadata_rejection(role: str, case: str) -> None:
    from pathlib import Path
    from runpy import run_path
    from uuid import UUID

    from marketplace.identity.domain.values import UserId

    # Both existing current-authority call sites share this detached
    # comparison. The actual conflict wrapper/order is separate evidence.
    expected = UserId(UUID(int=1))
    observed: object = expected
    if case == "unequal":
        observed = UserId(UUID(int=2))
    elif case == "missing":
        observed = None
    elif case == "malformed":
        observed = _incomplete_value(UserId, value="invalid")
    changed = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "_current_owner_changed"
    ]
    assert role in {"registration", "target"}
    assert changed(observed, expected) is (case != "match")


@pytest.mark.parametrize(
    "case",
    [
        "match",
        "unequal-id",
        "unequal-owner",
        "missing-id",
        "missing-owner",
        "malformed-id",
        "malformed-owner",
        "malformed-expected-id",
        "malformed-expected-owner",
        "both-malformed-id",
        "both-malformed-owner",
    ],
)
def test_replacement_identity_binding_metadata(case: str) -> None:
    from pathlib import Path
    from runpy import run_path
    from uuid import UUID

    from marketplace.identity.domain.values import UserId

    # Four detached scalar metadata fields, never a transaction or record.
    expected_id: object = SavedSearchId(UUID(int=1))
    expected_owner: object = UserId(UUID(int=2))
    replacement_id: object = expected_id
    replacement_owner: object = expected_owner
    if case == "unequal-id":
        replacement_id = SavedSearchId(UUID(int=3))
    elif case == "unequal-owner":
        replacement_owner = UserId(UUID(int=4))
    elif case == "missing-id":
        replacement_id = None
    elif case == "missing-owner":
        replacement_owner = None
    elif case in {"malformed-id", "both-malformed-id"}:
        replacement_id = _incomplete_value(SavedSearchId, value="invalid")
        if case == "both-malformed-id":
            expected_id = replacement_id
    elif case in {"malformed-owner", "both-malformed-owner"}:
        replacement_owner = _incomplete_value(UserId, value="invalid")
        if case == "both-malformed-owner":
            expected_owner = replacement_owner
    elif case == "malformed-expected-id":
        expected_id = _incomplete_value(SavedSearchId, value="invalid")
    elif case == "malformed-expected-owner":
        expected_owner = _incomplete_value(UserId, value="invalid")
    validate = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "_validate_replacement_identity_binding"
    ]
    args = (expected_id, expected_owner, replacement_id, replacement_owner)
    if case == "match":
        assert validate(*args) is None
    else:
        with pytest.raises(SavedSearchValidationError):
            validate(*args)


def _round2_owned_fixture() -> _OwnedFixture:
    from datetime import UTC, datetime, timedelta
    from types import MappingProxyType, SimpleNamespace
    from uuid import UUID

    from marketplace.discovery.domain.criteria import KeywordFilter
    from marketplace.discovery.domain.saved_search import (
        SavedSearch,
        SavedSearchCriteria,
    )
    from marketplace.identity.domain.legal import (
        PrivacyNoticeAcknowledgment,
        RequiredLegalVersions,
        TermsOfServiceAcceptance,
    )
    from marketplace.identity.domain.user import RegisteredUser
    from marketplace.identity.domain.values import UserId

    actor = TrustedTelegramIdentity(TelegramUserId(1234), None)
    versions = RequiredLegalVersions("terms-test", "privacy-test")
    when = datetime(2026, 1, 1, tzinfo=UTC)
    owner = UserId(UUID(int=2))
    requested_id = SavedSearchId(UUID(int=1))
    user = RegisteredUser(
        user_id=owner,
        telegram_identity=actor,
        display_name="Synthetic",
        terms_acceptance=TermsOfServiceAcceptance(versions.terms_version, when),
        privacy_notice_acknowledgment=PrivacyNoticeAcknowledgment(
            versions.privacy_notice_version, when
        ),
    )
    original = SavedSearch.create(
        saved_search_id=requested_id,
        owner_user_id=owner,
        criteria=SavedSearchCriteria(keyword=KeywordFilter("fixture")),
        created_at=when,
    )
    proposal = original.remove(
        owner_user_id=owner, removed_at=when + timedelta(seconds=1)
    )
    source = SimpleNamespace(
        required_legal_versions=versions,
        users=MappingProxyType({actor.telegram_user_id: user}),
        removal_access_by_user=MappingProxyType({owner: True}),
        saved_searches=MappingProxyType({requested_id: original}),
    )
    return actor, versions, owner, requested_id, user, original, proposal, source


async def _round2_observe_owned(
    session: _ObservedRemovalSession, fixture: _OwnedFixture
) -> None:
    actor, versions, owner, requested_id, user, original, _, _ = fixture
    assert session.required_legal_versions == versions
    assert (
        await session.identity_lookup.get_by_telegram_user_id(actor.telegram_user_id)
        is user
    )
    assert await session.removal_access_policy.can_remove_saved_searches(owner) is True
    assert await session.saved_searches.get_by_id(requested_id) is original
    assert session._observed_versions == versions
    assert session._observed_users == {actor.telegram_user_id: user}
    assert session._observed_removal_access == {owner: True}
    assert session._observed_records == {requested_id: original}


@pytest.mark.parametrize(
    "probe", ["observe", "lookup-denial", "target-owner-denial", "replacement-denial"]
)
def test_stage_binding_is_checked_before_content(
    probe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pathlib import Path
    from runpy import run_path

    from marketplace.discovery.application import saved_search_validation
    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchAccessDeniedError,
    )

    fixture = _round2_owned_fixture()
    actor, _, owner, requested_id, _, original, proposal, source = fixture
    factory = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "InMemorySavedSearchRemovalUnitOfWork"
    ]
    namespace = factory._validate_stage_observations.__globals__
    real_lookup = namespace["_observed_lookup_matches"]
    real_target = namespace["_stage_observed_owner"]
    real_binding = namespace["_validate_observed_owner_binding"]
    real_replacement = namespace["_validate_replacement_identity_binding"]
    real_complete = saved_search_validation.validate_stored_record
    events: list[str] = []
    replacement_calls: list[tuple[object, ...]] = []

    def observe_lookup(
        count: int, returned: TelegramUserId, lookup: TelegramUserId
    ) -> bool:
        assert (count, returned, lookup) == (
            1,
            actor.telegram_user_id,
            actor.telegram_user_id,
        )
        assert real_lookup(count, returned, lookup) is True
        events.append("lookup")
        return probe != "lookup-denial"

    def observe_target(
        expected: UserId, target: UserId, observed: UserId | None
    ) -> UserId | None:
        assert expected == target == owner
        assert observed == (None if probe == "lookup-denial" else owner)
        result = real_target(expected, target, observed)
        assert result == observed
        events.append("target-owner")
        return None if probe == "target-owner-denial" else result

    def observe_binding(
        expected: UserId, observed: UserId | None, permission: bool | None
    ) -> None:
        assert expected == owner and permission is True
        assert observed == (
            None if probe in {"lookup-denial", "target-owner-denial"} else owner
        )
        events.append("owner-binding")
        return real_binding(expected, observed, permission)

    def observe_replacement(
        expected_id: object,
        expected_owner: object,
        replacement_id: object,
        replacement_owner: object,
    ) -> None:
        args = (expected_id, expected_owner, replacement_id, replacement_owner)
        assert args == (requested_id, owner, requested_id, owner)
        replacement_calls.append(args)
        real_replacement(*args)
        events.append("replacement-binding")
        if probe == "replacement-denial":
            raise SavedSearchValidationError("Synthetic detached replacement denial")

    def observe_content(value: object) -> SavedSearch:
        assert value is original or value is proposal
        events.append("content")
        return real_complete(value)

    monkeypatch.setitem(namespace, "_observed_lookup_matches", observe_lookup)
    monkeypatch.setitem(namespace, "_stage_observed_owner", observe_target)
    monkeypatch.setitem(namespace, "_validate_observed_owner_binding", observe_binding)
    monkeypatch.setitem(
        namespace, "_validate_replacement_identity_binding", observe_replacement
    )
    monkeypatch.setattr(
        saved_search_validation, "validate_stored_record", observe_content
    )

    async def verify() -> None:
        async with factory(source) as session:
            await _round2_observe_owned(session, fixture)
            failure = None
            try:
                # Validation only, never actual stage or publication.
                session._validate_stage_observations(original, proposal)
            except Exception as error:
                failure = error
            assert session._private_stage is None and session.rollbacks == 0
            assert (
                source.saved_searches[requested_id] is original
                and not original.is_removed
            )
            assert events[:3] == ["lookup", "target-owner", "owner-binding"]
            if probe in {"lookup-denial", "target-owner-denial"}:
                assert type(failure) is SavedSearchAccessDeniedError
                assert failure.args == (
                    "Required owner binding is absent or not affirmative",
                )
                assert failure.__cause__ is None and failure.__context__ is None
                assert events == ["lookup", "target-owner", "owner-binding"]
                assert replacement_calls == []
                return
            # At this point all existing authority observations and checks
            # actually ran; the exact replacement binding must be reached
            # before any complete content validation.
            assert replacement_calls == [(requested_id, owner, requested_id, owner)], (
                events
            )
            assert events[:4] == [
                "lookup",
                "target-owner",
                "owner-binding",
                "replacement-binding",
            ]
            if probe == "replacement-denial":
                assert type(failure) is SavedSearchValidationError
                assert failure.args == ("Synthetic detached replacement denial",)
                assert events == [
                    "lookup",
                    "target-owner",
                    "owner-binding",
                    "replacement-binding",
                ]
            else:
                assert failure is None
                assert events[4:] == ["content", "content", "content"]

    asyncio.run(verify())


@pytest.mark.parametrize(
    "probe",
    ["observe", "identity-denial", "current-owner-denial", "target-owner-denial"],
)
def test_current_binding_is_checked_before_content(
    probe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pathlib import Path
    from runpy import run_path

    from marketplace.discovery.application import saved_search_validation
    from marketplace.discovery.application.saved_search_ports import (
        ConcurrentSavedSearchUpdateError,
        SavedSearchRemovalStageAck,
    )
    from marketplace.discovery.domain.saved_search import SavedSearch

    fixture = _round2_owned_fixture()
    actor, versions, owner, requested_id, user, original, proposal, source = fixture
    factory = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "InMemorySavedSearchRemovalUnitOfWork"
    ]
    namespace = factory._validate_current_authority.__globals__
    real_identity = namespace["validate_identity_lookup_response"]
    real_owner = namespace["_current_owner_changed"]
    real_metadata = saved_search_validation.validate_record_identity_and_owner
    real_complete = saved_search_validation.validate_stored_record
    real_remove = SavedSearch.remove
    events: list[str] = []
    owner_calls: list[tuple[object, object]] = []

    def observe_identity(
        actual_actor: object, actual_user: object, actual_versions: object
    ) -> ActorRegistrationOutcome:
        assert (
            actual_actor == actor
            and actual_user is user
            and actual_versions == versions
        )
        result = real_identity(actual_actor, actual_user, actual_versions)
        assert result.user_id == owner
        events.append("identity")
        if probe == "identity-denial":
            raise SavedSearchValidationError("Synthetic current identity denial")
        return result

    def observe_owner(observed: UserId | None, expected: UserId) -> bool:
        assert observed == expected == owner
        assert real_owner(observed, expected) is False
        owner_calls.append((observed, expected))
        events.append("owner")
        return (probe == "current-owner-denial" and len(owner_calls) == 1) or (
            probe == "target-owner-denial" and len(owner_calls) == 2
        )

    def observe_metadata(value: object, target_id: SavedSearchId) -> UserId:
        assert value is original and target_id == requested_id
        result = real_metadata(value, target_id)
        assert result == owner
        events.append("target-metadata")
        return result

    def observe_content(value: object) -> SavedSearch:
        if value is proposal:
            assert probe == "observe"
            events.append("replacement-content")
        else:
            assert value is original
            events.append("content")
        return real_complete(value)

    def observe_canonical(
        self: SavedSearch, *, owner_user_id: UserId, removed_at: datetime
    ) -> SavedSearch:
        assert probe == "observe" and self == original
        assert owner_user_id == owner and removed_at == proposal.removed_at
        result = real_remove(self, owner_user_id=owner_user_id, removed_at=removed_at)
        assert result == proposal
        events.append("canonical-reconstruction")
        return result

    async def verify() -> None:
        async with factory(source) as session:
            await _round2_observe_owned(session, fixture)
            assert (
                await session.stage_removal(original, proposal)
                is SavedSearchRemovalStageAck.STAGED
            )
            assert session._private_stage == (original, proposal)
            current = session._observe_current_authority()
            assert current == (versions, user, True, original)
            # Inject denial only AFTER genuine prior staging and matching own
            # fresh observations. No altered identity, grant, or commit.
            monkeypatch.setitem(
                namespace, "validate_identity_lookup_response", observe_identity
            )
            monkeypatch.setitem(namespace, "_current_owner_changed", observe_owner)
            monkeypatch.setattr(
                saved_search_validation,
                "validate_record_identity_and_owner",
                observe_metadata,
            )
            monkeypatch.setattr(
                saved_search_validation, "validate_stored_record", observe_content
            )
            if probe == "observe":
                monkeypatch.setattr(SavedSearch, "remove", observe_canonical)
                session._validate_current_authority(current)
                assert events == [
                    "identity",
                    "owner",
                    "target-metadata",
                    "owner",
                    "content",
                    "content",
                    "replacement-content",
                    "canonical-reconstruction",
                ]
                assert owner_calls == [(owner, owner), (owner, owner)]
            else:
                with pytest.raises(ConcurrentSavedSearchUpdateError) as caught:
                    session._validate_current_authority(current)
                expected_events = {
                    "identity-denial": ["identity"],
                    "current-owner-denial": ["identity", "owner"],
                    "target-owner-denial": [
                        "identity",
                        "owner",
                        "target-metadata",
                        "owner",
                    ],
                }[probe]
                assert events == expected_events
                assert type(caught.value) is ConcurrentSavedSearchUpdateError
                expected_message = (
                    "Saved search target changed"
                    if probe == "target-owner-denial"
                    else "Saved search authority changed"
                )
                assert caught.value.args == (expected_message,)
                assert (
                    caught.value.__cause__ is None and caught.value.__context__ is None
                )
                assert not getattr(caught.value, "__notes__", ())
            assert session._private_stage == (original, proposal)
            assert session.rollbacks == 0
            assert (
                source.saved_searches[requested_id] is original
                and not original.is_removed
            )
        assert session._private_stage is None and session.rollbacks == 1

    asyncio.run(verify())


@pytest.mark.parametrize("case", ["missing-id", "malformed-id"])
def test_removal_metadata_denial_stops_downstream_work(
    case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from marketplace.discovery.application import saved_search_removal
    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchUnavailableError,
    )
    from marketplace.discovery.domain.saved_search import SavedSearch

    fixture = _round2_owned_fixture()
    actor, versions, owner, requested_id, user, _, _, _ = fixture
    own_metadata = (
        _incomplete_value(SavedSearch, owner_user_id=owner)
        if case == "missing-id"
        else _incomplete_value(
            SavedSearch,
            owner_user_id=owner,
            saved_search_id=_incomplete_value(SavedSearchId, value="invalid"),
        )
    )
    events: list[str] = []
    real_metadata = saved_search_removal.validate_record_identity_and_owner

    def observe_metadata(raw: object, target_id: SavedSearchId) -> UserId:
        assert raw is own_metadata and target_id == requested_id
        events.append("metadata")
        return real_metadata(raw, target_id)

    def forbidden(*_: object) -> NoReturn:
        events.append("unexpected-downstream")
        raise AssertionError("Malformed metadata must not reach downstream work")

    monkeypatch.setattr(
        saved_search_removal, "validate_record_identity_and_owner", observe_metadata
    )
    monkeypatch.setattr(saved_search_removal, "_require_removal_owner", forbidden)
    monkeypatch.setattr(saved_search_removal, "validate_stored_record", forbidden)

    class DenialOnlyRecorder:
        def acquire(self) -> Self:
            events.append("factory")
            return self

        async def __aenter__(self) -> Self:
            events.append("enter")
            return self

        async def __aexit__(self, *_: object) -> None:
            events.append("exit")

        @property
        def required_legal_versions(self) -> RequiredLegalVersions:
            events.append("legal")
            return versions

        @property
        def identity_lookup(self) -> Self:
            events.append("identity-port")
            return self

        async def get_by_telegram_user_id(
            self, lookup: TelegramUserId
        ) -> RegisteredUser:
            assert lookup == actor.telegram_user_id
            events.append("identity")
            return user

        @property
        def removal_access_policy(self) -> Self:
            events.append("permission-port")
            return self

        async def can_remove_saved_searches(self, observed: UserId) -> bool:
            assert observed == owner
            events.append("permission")
            return True

        @property
        def saved_searches(self) -> Self:
            events.append("target-port")
            return self

        async def get_by_id(self, lookup: SavedSearchId) -> SavedSearch:
            assert lookup == requested_id
            events.append("malformed-own-metadata")
            return own_metadata

    service = SavedSearchRemovalService(
        cast(SavedSearchRemovalFactory, DenialOnlyRecorder().acquire), clock=forbidden
    )
    with pytest.raises(SavedSearchUnavailableError) as caught:
        asyncio.run(
            service.remove_saved_search(actor=actor, saved_search_id=requested_id)
        )
    assert type(caught.value) is SavedSearchUnavailableError
    assert caught.value.args == ("Saved search operation unavailable",)
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert not getattr(caught.value, "__notes__", ())
    assert events == [
        "factory",
        "enter",
        "legal",
        "identity-port",
        "identity",
        "permission-port",
        "permission",
        "target-port",
        "malformed-own-metadata",
        "metadata",
        "exit",
    ]


def test_removal_active_reentry_preserves_private_stage() -> None:
    from pathlib import Path
    from runpy import run_path

    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchRemovalStageAck,
    )

    fixture = _round2_owned_fixture()
    _, _, _, requested_id, _, original, proposal, source = fixture
    observations: list[str] = []

    class RecordingSource:
        @property
        def required_legal_versions(self) -> RequiredLegalVersions:
            observations.append("legal")
            return source.required_legal_versions

        @property
        def users(self) -> Mapping[TelegramUserId, RegisteredUser]:
            observations.append("identity")
            return source.users

        @property
        def removal_access_by_user(self) -> Mapping[UserId, bool]:
            observations.append("permission")
            return source.removal_access_by_user

        @property
        def saved_searches(self) -> Mapping[SavedSearchId, SavedSearch]:
            observations.append("target")
            return source.saved_searches

    factory = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "InMemorySavedSearchRemovalUnitOfWork"
    ]

    async def verify() -> None:
        async with factory(RecordingSource()) as session:
            await _round2_observe_owned(session, fixture)
            assert observations == ["legal", "identity", "permission", "target"]
            assert (
                await session.stage_removal(original, proposal)
                is SavedSearchRemovalStageAck.STAGED
            )
            assert session._private_stage == (original, proposal)
            prior = (
                session._observed_versions,
                dict(session._observed_users),
                dict(session._observed_removal_access),
                dict(session._observed_records),
            )
            rejected = None
            try:
                # A session reentry attempt only. Never perform a second stage.
                await session.__aenter__()
            except RuntimeError as error:
                rejected = error
            assert session._private_stage == (original, proposal)
            assert source.saved_searches[requested_id] is original
            assert rejected is not None, (
                observations,
                session._observed_versions,
                session._observed_users,
                session._observed_removal_access,
                session._observed_records,
            )
            assert observations == ["legal", "identity", "permission", "target"]
            assert (
                session._observed_versions,
                session._observed_users,
                session._observed_removal_access,
                session._observed_records,
            ) == prior
            assert session._active and session.rollbacks == 0
        assert session._private_stage is None and session.rollbacks == 1

    asyncio.run(verify())


@pytest.mark.parametrize("boundary", ["legal", "identity", "permission", "target"])
@pytest.mark.parametrize("failure", ["ordinary", "cancellation"])
def test_removal_partial_entry_cleans_snapshot(boundary: str, failure: str) -> None:
    from pathlib import Path
    from runpy import run_path

    fixture = _round2_owned_fixture()
    _, _, _, requested_id, _, original, _, source = fixture
    observations: list[str] = []
    fault = (
        RuntimeError("Synthetic acquisition fault")
        if failure == "ordinary"
        else asyncio.CancelledError()
    )
    cleanups: list[str] = []

    class FaultingSource:
        def observe[V](self, name: str, value: V) -> V:
            observations.append(name)
            if name == boundary:
                raise fault
            return value

        @property
        def required_legal_versions(self) -> RequiredLegalVersions:
            return self.observe("legal", source.required_legal_versions)

        @property
        def users(self) -> Mapping[TelegramUserId, RegisteredUser]:
            return self.observe("identity", source.users)

        @property
        def removal_access_by_user(self) -> Mapping[UserId, bool]:
            return self.observe("permission", source.removal_access_by_user)

        @property
        def saved_searches(self) -> Mapping[SavedSearchId, SavedSearch]:
            return self.observe("target", source.saved_searches)

    base = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "InMemorySavedSearchRemovalUnitOfWork"
    ]

    class RecordingSession(base):
        async def __aexit__(self, *args: object) -> None:
            cleanups.append("exit")
            return await super().__aexit__(*args)

        async def rollback(self) -> None:
            cleanups.append("rollback")
            return await super().rollback()

    session = RecordingSession(FaultingSource())

    async def verify() -> None:
        with pytest.raises(type(fault)) as caught:
            async with session:
                pytest.fail("Synthetic acquisition fault failed to prevent entry")
        assert caught.value is fault
        ordered = ["legal", "identity", "permission", "target"]
        assert observations == ordered[: ordered.index(boundary) + 1]
        assert cleanups == [] and session.rollbacks == 0
        assert not session._active and session._private_stage is None
        assert source.saved_searches[requested_id] is original
        snapshots = (
            session._required_versions,
            session._users,
            session._removal_access,
            session._records,
            session._observed_versions,
            session._observed_users,
            session._observed_removal_access,
            session._observed_records,
        )
        assert snapshots == (None, {}, {}, {}, None, {}, {}, {}), (boundary, snapshots)

    asyncio.run(verify())


@pytest.mark.parametrize(
    ("create", "read", "remove"),
    [
        (False, False, None),
        (True, False, None),
        (False, True, None),
        (True, True, None),
        (True, True, False),
        (False, False, True),
        (True, True, True),
    ],
)
def test_removal_shared_permission_is_independent_and_default_denied(
    create: bool, read: bool, remove: bool | None
) -> None:
    from pathlib import Path
    from runpy import run_path

    actor, versions, owner, requested_id, user, original, _, _ = _round2_owned_fixture()
    namespace = run_path(str(Path(__file__).with_name("in_memory.py")))
    options = {} if remove is None else {"removal_access_by_user": {owner: remove}}
    store = namespace["InMemorySavedSearchStore"](
        users={actor.telegram_user_id: user},
        required_legal_versions=versions,
        access_by_user={owner: create},
        read_access_by_user={owner: read},
        saved_searches={requested_id: original},
        **options,
    )

    async def verify() -> None:
        async with namespace["InMemorySavedSearchUnitOfWork"](store) as existing:
            async with namespace["InMemorySavedSearchRemovalUnitOfWork"](
                store
            ) as removal:
                assert (
                    await existing.access_policy.can_create_saved_search(owner)
                    is create
                )
                assert (
                    await existing.access_policy.can_read_saved_searches(owner) is read
                )
                assert removal.required_legal_versions == versions
                assert (
                    await removal.identity_lookup.get_by_telegram_user_id(
                        actor.telegram_user_id
                    )
                    is user
                )
                # Actual independent permission decision; no target read or stage.
                decision = (
                    await removal.removal_access_policy.can_remove_saved_searches(owner)
                )
                assert decision is (remove is True), (create, read, remove, decision)
                assert removal._private_stage is None
        assert (
            store.saved_searches[requested_id] is original and not original.is_removed
        )

    asyncio.run(verify())


def test_removal_shared_permission_snapshot_and_fresh_denial() -> None:
    from pathlib import Path
    from runpy import run_path

    from marketplace.discovery.application.saved_search_ports import (
        ConcurrentSavedSearchUpdateError,
        SavedSearchRemovalStageAck,
    )

    fixture = _round2_owned_fixture()
    actor, versions, owner, requested_id, user, original, proposal, _ = fixture
    namespace = run_path(str(Path(__file__).with_name("in_memory.py")))
    store = namespace["InMemorySavedSearchStore"](
        users={actor.telegram_user_id: user},
        required_legal_versions=versions,
        access_by_user={owner: True},
        read_access_by_user={owner: True},
        saved_searches={requested_id: original},
    )
    # Initialize the authorized own synthetic fixture through the shared
    # state attribute, independently of constructor grant retention.
    store.removal_access_by_user[owner] = True
    factory = namespace["InMemorySavedSearchRemovalUnitOfWork"]

    async def verify() -> None:
        async with factory(store) as session:
            await _round2_observe_owned(session, fixture)
            assert (
                await session.stage_removal(original, proposal)
                is SavedSearchRemovalStageAck.STAGED
            )
            assert session._private_stage == (original, proposal)
            # Withdraw only the mock permission. No real data or committed changes.
            store.removal_access_by_user[owner] = False
            assert (
                await session.removal_access_policy.can_remove_saved_searches(owner)
                is True
            )
            async with factory(store) as fresh:
                assert (
                    await fresh.removal_access_policy.can_remove_saved_searches(owner)
                    is False
                )
                assert fresh._private_stage is None
            async with namespace["InMemorySavedSearchUnitOfWork"](store) as existing:
                assert (
                    await existing.access_policy.can_create_saved_search(owner) is True
                )
                assert (
                    await existing.access_policy.can_read_saved_searches(owner) is True
                )
            current = session._observe_current_authority()
            assert current == (versions, user, False, original)
            with pytest.raises(ConcurrentSavedSearchUpdateError):
                session._validate_current_authority(current)
            assert store.saved_searches[requested_id] is original
            assert session._private_stage == (original, proposal)
        assert session._private_stage is None and session.rollbacks == 1

    asyncio.run(verify())


def _round4_current_pair_fixture() -> _OwnedFixture:
    from dataclasses import replace
    from datetime import timedelta
    from types import MappingProxyType, SimpleNamespace

    actor, versions, owner, requested_id, user, original, _, source = (
        _round2_owned_fixture()
    )
    original = replace(
        original,
        name="Synthetic fixture",
        alerts_enabled=True,
        updated_at=original.created_at + timedelta(seconds=2),
    )
    proposal = original.remove(
        owner_user_id=owner, removed_at=original.updated_at + timedelta(seconds=1)
    )
    source = SimpleNamespace(
        required_legal_versions=versions,
        users=source.users,
        removal_access_by_user=source.removal_access_by_user,
        saved_searches=MappingProxyType({requested_id: original}),
    )
    return actor, versions, owner, requested_id, user, original, proposal, source


def test_current_validation_reconstructs_exact_staged_pair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pathlib import Path
    from runpy import run_path

    from marketplace.discovery.application import saved_search_validation
    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchRemovalStageAck,
    )
    from marketplace.discovery.domain.saved_search import SavedSearch

    fixture = _round4_current_pair_fixture()
    _, versions, owner, requested_id, user, original, proposal, source = fixture
    factory = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "InMemorySavedSearchRemovalUnitOfWork"
    ]
    real_validate = saved_search_validation.validate_stored_record
    real_remove = SavedSearch.remove
    complete_records: list[object] = []
    transitions: list[object] = []

    def observe_validation(value: object) -> SavedSearch:
        validated = real_validate(value)
        complete_records.append(value)
        return validated

    def observe_remove(
        self: SavedSearch, *, owner_user_id: UserId, removed_at: datetime
    ) -> SavedSearch:
        assert (
            self == original
            and owner_user_id == owner
            and removed_at == proposal.removed_at
        )
        result = real_remove(self, owner_user_id=owner_user_id, removed_at=removed_at)
        assert result == proposal
        transitions.append(result)
        return result

    async def verify() -> None:
        async with factory(source) as session:
            await _round2_observe_owned(session, fixture)
            assert (
                await session.stage_removal(original, proposal)
                is SavedSearchRemovalStageAck.STAGED
            )
            assert session._private_stage == (original, proposal)
            current = session._observe_current_authority()
            assert current == (versions, user, True, original)
            monkeypatch.setattr(
                saved_search_validation, "validate_stored_record", observe_validation
            )
            monkeypatch.setattr(SavedSearch, "remove", observe_remove)
            session._validate_current_authority(current)
            assert session._private_stage == (original, proposal)
            assert source.saved_searches[requested_id] is original
            assert original in complete_records
            assert proposal in complete_records, (complete_records, transitions)
            assert transitions == [proposal]
        assert session._private_stage is None and session.rollbacks == 1

    asyncio.run(verify())


@pytest.mark.parametrize(
    "invalid",
    [
        "changed-name",
        "changed-criteria",
        "changed-created-time",
        "active-replacement",
        "unequal-times",
        "earlier-time",
        "removed-alerts-enabled",
    ],
)
def test_current_validation_rejects_noncanonical_replacement(
    invalid: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace
    from datetime import timedelta
    from pathlib import Path
    from runpy import run_path

    from marketplace.discovery.application import saved_search_validation
    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchRemovalStageAck,
    )
    from marketplace.discovery.domain.criteria import KeywordFilter
    from marketplace.discovery.domain.saved_search import (
        SavedSearch,
        SavedSearchCriteria,
    )

    fixture = _round4_current_pair_fixture()
    _, versions, owner, requested_id, user, original, proposal, source = fixture
    malformed = proposal
    assert proposal.removed_at is not None
    if invalid == "changed-name":
        malformed = replace(proposal, name="Changed synthetic fixture")
    elif invalid == "changed-criteria":
        malformed = replace(
            proposal, criteria=SavedSearchCriteria(keyword=KeywordFilter("changed"))
        )
    elif invalid == "changed-created-time":
        malformed = replace(
            proposal, created_at=original.created_at + timedelta(seconds=1)
        )
    elif invalid == "active-replacement":
        malformed = replace(proposal, removed_at=None)
    elif invalid == "unequal-times":
        malformed = replace(
            proposal, updated_at=proposal.updated_at + timedelta(seconds=1)
        )
    elif invalid == "earlier-time":
        earlier = original.created_at + timedelta(seconds=1)
        malformed = replace(proposal, updated_at=earlier, removed_at=earlier)
    elif invalid == "removed-alerts-enabled":
        malformed = _incomplete_value(
            SavedSearch,
            saved_search_id=requested_id,
            owner_user_id=owner,
            criteria=proposal.criteria,
            name=proposal.name,
            alerts_enabled=True,
            created_at=proposal.created_at,
            updated_at=proposal.updated_at,
            removed_at=proposal.removed_at,
        )
    assert malformed != proposal
    assert (
        malformed.saved_search_id == requested_id and malformed.owner_user_id == owner
    )
    factory = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "InMemorySavedSearchRemovalUnitOfWork"
    ]
    real_validate = saved_search_validation.validate_stored_record
    observed: list[object] = []

    def observe_validation(value: object) -> SavedSearch:
        observed.append(value)
        return real_validate(value)

    async def verify() -> None:
        async with factory(source) as session:
            await _round2_observe_owned(session, fixture)
            assert (
                await session.stage_removal(original, proposal)
                is SavedSearchRemovalStageAck.STAGED
            )
            assert session._private_stage == (original, proposal)
            current = session._observe_current_authority()
            assert current == (versions, user, True, original)
            # Controlled corruption of a private synthetic pair ONLY, after
            # genuine safe staging. No commit or actual stored target changes.
            session._private_stage = (original, malformed)
            monkeypatch.setattr(
                saved_search_validation, "validate_stored_record", observe_validation
            )
            failure = None
            try:
                session._validate_current_authority(current)
            except Exception as error:
                failure = error
            assert original in observed
            assert (
                source.saved_searches[requested_id] is original
                and not original.is_removed
            )
            assert session._private_stage == (original, malformed)
            assert type(failure) is SavedSearchValidationError, (
                invalid,
                failure,
                observed,
            )
        assert session._private_stage is None and session.rollbacks == 1

    asyncio.run(verify())


@pytest.mark.parametrize("record", ["terms", "privacy"])
def test_current_validation_rejects_effective_legal_record_drift(record: str) -> None:
    from dataclasses import replace
    from datetime import timedelta
    from pathlib import Path
    from runpy import run_path
    from types import MappingProxyType, SimpleNamespace

    from marketplace.discovery.application.saved_search_ports import (
        ConcurrentSavedSearchUpdateError,
        SavedSearchRemovalStageAck,
    )

    fixture = _round4_current_pair_fixture()
    actor, versions, owner, requested_id, user, original, proposal, original_source = (
        fixture
    )
    source = SimpleNamespace(
        required_legal_versions=versions,
        users=original_source.users,
        removal_access_by_user=original_source.removal_access_by_user,
        saved_searches=original_source.saved_searches,
    )
    factory = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "InMemorySavedSearchRemovalUnitOfWork"
    ]

    async def verify() -> None:
        async with factory(source) as session:
            await _round2_observe_owned(session, fixture)
            assert (
                await session.stage_removal(original, proposal)
                is SavedSearchRemovalStageAck.STAGED
            )
            assert session._private_stage == (original, proposal)
            if record == "terms":
                assert user.terms_acceptance is not None
                changed = replace(
                    user,
                    terms_acceptance=replace(
                        user.terms_acceptance,
                        accepted_at=user.terms_acceptance.accepted_at
                        + timedelta(seconds=1),
                    ),
                )
            else:
                assert user.privacy_notice_acknowledgment is not None
                changed = replace(
                    user,
                    privacy_notice_acknowledgment=replace(
                        user.privacy_notice_acknowledgment,
                        acknowledged_at=(
                            user.privacy_notice_acknowledgment.acknowledged_at
                            + timedelta(seconds=1)
                        ),
                    ),
                )
            assert changed.user_id == owner and changed.telegram_identity == actor
            source.users = MappingProxyType({actor.telegram_user_id: changed})
            current = session._observe_current_authority()
            assert current == (versions, changed, True, original)
            assert current[1] != user
            with pytest.raises(ConcurrentSavedSearchUpdateError) as caught:
                session._validate_current_authority(current)
            assert type(caught.value) is ConcurrentSavedSearchUpdateError
            assert caught.value.args == ("Saved search authority changed",)
            assert caught.value.__cause__ is None and caught.value.__context__ is None
            assert source.saved_searches[requested_id] is original
            assert session._private_stage == (original, proposal)
        assert session._private_stage is None and session.rollbacks == 1

    asyncio.run(verify())


@pytest.mark.parametrize(
    "lifecycle", ["before-entry", "active-empty", "rolled-back", "closed"]
)
def test_removal_commit_enforces_actual_lifecycle(
    lifecycle: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pathlib import Path
    from runpy import run_path

    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchRemovalStageAck,
    )

    fixture = _round2_owned_fixture()
    _, _, _, requested_id, _, original, proposal, source = fixture
    factory = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "InMemorySavedSearchRemovalUnitOfWork"
    ]
    real_lifecycle = factory._validate_commit_lifecycle
    checks: list[tuple[bool, bool, bool, bool]] = []

    def observe_lifecycle(session: _ObservedRemovalSession) -> None:
        checks.append(
            (
                session._active,
                session._closed,
                session._rolled_back,
                session._private_stage is not None,
            )
        )
        return real_lifecycle(session)

    async def verify() -> None:
        session = factory(source)
        if lifecycle == "active-empty":
            await session.__aenter__()
        elif lifecycle == "rolled-back":
            await session.__aenter__()
            await _round2_observe_owned(session, fixture)
            assert (
                await session.stage_removal(original, proposal)
                is SavedSearchRemovalStageAck.STAGED
            )
            await session.rollback()
            assert session.rollbacks == 1
        elif lifecycle == "closed":
            async with session:
                assert session._private_stage is None
        before = (
            session._active,
            session._closed,
            session._rolled_back,
            session._private_stage is not None,
        )
        expected = {
            "before-entry": (False, False, False, False),
            "active-empty": (True, False, False, False),
            "rolled-back": (False, False, True, False),
            "closed": (False, True, False, False),
        }[lifecycle]
        assert before == expected
        with pytest.raises(RuntimeError) as direct:
            real_lifecycle(session)
        expected_message = (
            "Private removal stage is missing"
            if lifecycle == "active-empty"
            else "Removal snapshot is not active for commit validation"
        )
        assert direct.value.args == (expected_message,)
        monkeypatch.setattr(factory, "_validate_commit_lifecycle", observe_lifecycle)
        rollbacks_before = session.rollbacks
        failure = None
        try:
            # Actual callable must enforce the existing lifecycle; no receipt or state effect.
            await session.commit()
        except Exception as error:
            failure = error
        finally:
            assert source.saved_searches[requested_id] is original
            assert (
                session._private_stage is None and session.rollbacks == rollbacks_before
            )
            if session._active:
                await session.__aexit__(None, None, None)
        assert checks == [expected], (before, checks, type(failure).__name__)
        assert type(failure) is RuntimeError
        assert failure.args == (expected_message,)

    asyncio.run(verify())


@pytest.mark.parametrize(
    "current_state", ["unchanged", "permission-denied", "target-absent"]
)
def test_removal_commit_observes_and_revalidates_current_authority(
    current_state: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pathlib import Path
    from runpy import run_path
    from types import MappingProxyType

    from marketplace.discovery.application.saved_search_ports import (
        ConcurrentSavedSearchUpdateError,
        SavedSearchRemovalStageAck,
        SavedSearchUnavailableError,
    )

    fixture = _round2_owned_fixture()
    _, versions, owner, requested_id, user, original, proposal, source = fixture
    source_reads: list[str] = []
    actual_permission = True
    actual_target = original

    class RecordingSource:
        @property
        def required_legal_versions(self) -> RequiredLegalVersions:
            source_reads.append("legal")
            return versions

        @property
        def users(self) -> Mapping[TelegramUserId, RegisteredUser]:
            source_reads.append("identity")
            return source.users

        @property
        def removal_access_by_user(self) -> Mapping[UserId, bool]:
            source_reads.append("permission")
            return MappingProxyType({owner: actual_permission})

        @property
        def saved_searches(self) -> Mapping[SavedSearchId, SavedSearch]:
            source_reads.append("target")
            return MappingProxyType(
                {requested_id: actual_target} if actual_target is not None else {}
            )

    factory = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "InMemorySavedSearchRemovalUnitOfWork"
    ]
    real_validate = factory._validate_current_authority
    validations: list[object] = []

    def observe_validation(
        session: _ObservedRemovalSession, current: _CurrentAuthority
    ) -> None:
        validations.append(current)
        return real_validate(session, current)

    async def verify() -> None:
        nonlocal actual_permission, actual_target
        async with factory(RecordingSource()) as session:
            await _round2_observe_owned(session, fixture)
            assert (
                await session.stage_removal(original, proposal)
                is SavedSearchRemovalStageAck.STAGED
            )
            assert session._private_stage == (original, proposal)
            # Direct prerequisite check, not a substitute for commit enforcement.
            session._validate_commit_lifecycle()
            assert source_reads == ["legal", "identity", "permission", "target"]
            if current_state == "permission-denied":
                actual_permission = False
            elif current_state == "target-absent":
                actual_target = None
            expected_current = (versions, user, actual_permission, actual_target)
            monkeypatch.setattr(
                factory, "_validate_current_authority", observe_validation
            )
            failure = None
            result = None
            try:
                result = await session.commit()
            except Exception as error:
                failure = error
            assert session._private_stage == (original, proposal)
            assert (
                source.saved_searches[requested_id] is original
                and not original.is_removed
            )
            assert result is None and session.rollbacks == 0
            # Distinct reached requirement: actual fresh reads following
            # accepted stage. Current validation/classification is dependent.
            assert source_reads[4:] == ["legal", "identity", "permission", "target"], (
                source_reads,
                validations,
                type(failure).__name__,
            )
            assert validations == [expected_current]
            expected_error = (
                SavedSearchUnavailableError
                if current_state == "unchanged"
                else ConcurrentSavedSearchUpdateError
            )
            assert type(failure) is expected_error
            assert (
                cast(Exception, failure).__cause__ is None
                and cast(Exception, failure).__context__ is None
            )
        assert session._private_stage is None and session.rollbacks == 1

    asyncio.run(verify())


def test_removal_commit_rechecks_complete_private_pair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pathlib import Path
    from runpy import run_path

    from marketplace.discovery.application import saved_search_validation
    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchRemovalStageAck,
        SavedSearchUnavailableError,
    )
    from marketplace.discovery.domain.saved_search import SavedSearch

    fixture = _round4_current_pair_fixture()
    _, versions, owner, requested_id, user, original, proposal, source = fixture
    factory = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "InMemorySavedSearchRemovalUnitOfWork"
    ]
    real_observe = factory._observe_current_authority
    real_validate = saved_search_validation.validate_stored_record
    real_remove = SavedSearch.remove
    events: list[str] = []

    def observe_current(
        session: _ObservedRemovalSession,
    ) -> _CurrentAuthority:
        current = real_observe(session)
        assert current == (versions, user, True, original)
        events.append("fresh-current")
        return current

    def observe_complete(value: object) -> SavedSearch:
        validated = real_validate(value)
        if value is proposal:
            events.append("replacement")
        else:
            assert value is original
            events.append("current-or-expected")
        return validated

    def observe_canonical(
        self: SavedSearch, *, owner_user_id: UserId, removed_at: datetime
    ) -> SavedSearch:
        assert (
            self == original
            and owner_user_id == owner
            and removed_at == proposal.removed_at
        )
        result = real_remove(self, owner_user_id=owner_user_id, removed_at=removed_at)
        assert result == proposal
        events.append("canonical")
        return result

    async def verify() -> None:
        async with factory(source) as session:
            await _round2_observe_owned(session, fixture)
            assert (
                await session.stage_removal(original, proposal)
                is SavedSearchRemovalStageAck.STAGED
            )
            assert session._private_stage == (original, proposal)
            session._validate_commit_lifecycle()
            monkeypatch.setattr(factory, "_observe_current_authority", observe_current)
            monkeypatch.setattr(
                saved_search_validation, "validate_stored_record", observe_complete
            )
            monkeypatch.setattr(SavedSearch, "remove", observe_canonical)
            failure = None
            try:
                await session.commit()
            except Exception as error:
                failure = error
            assert session._private_stage == (original, proposal)
            assert (
                source.saved_searches[requested_id] is original
                and not original.is_removed
            )
            # Whole exact pair check cannot be classified until fresh read
            # prerequisite is reached through actual commit.
            assert events[:1] == ["fresh-current"], (events, type(failure).__name__)
            assert events == [
                "fresh-current",
                "current-or-expected",
                "current-or-expected",
                "replacement",
                "canonical",
            ]
            assert type(failure) is SavedSearchUnavailableError
        assert session._private_stage is None and session.rollbacks == 1

    asyncio.run(verify())


def test_removal_validated_commit_remains_nonpublishing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pathlib import Path
    from runpy import run_path

    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchRemovalStageAck,
        SavedSearchUnavailableError,
    )

    fixture = _round4_current_pair_fixture()
    _, versions, _, requested_id, user, original, proposal, source = fixture
    factory = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "InMemorySavedSearchRemovalUnitOfWork"
    ]
    real_validate = factory._validate_current_authority
    completed: list[object] = []

    def observe_current_validation(
        session: _ObservedRemovalSession, current: _CurrentAuthority
    ) -> None:
        real_validate(session, current)
        completed.append(current)

    async def verify() -> None:
        async with factory(source) as session:
            await _round2_observe_owned(session, fixture)
            assert (
                await session.stage_removal(original, proposal)
                is SavedSearchRemovalStageAck.STAGED
            )
            assert session._private_stage == (original, proposal)
            session._validate_commit_lifecycle()
            monkeypatch.setattr(
                factory, "_validate_current_authority", observe_current_validation
            )
            failure = None
            result = None
            try:
                result = await session.commit()
            except Exception as error:
                failure = error
            assert result is None and source.saved_searches[requested_id] is original
            assert not original.is_removed and session._private_stage == (
                original,
                proposal,
            )
            # No claim of validated nonpublication based on a placeholder.
            assert completed == [(versions, user, True, original)], (
                completed,
                type(failure).__name__,
            )
            assert type(failure) is SavedSearchUnavailableError
            assert session.rollbacks == 0
        assert session._private_stage is None and session.rollbacks == 1

    asyncio.run(verify())


@pytest.mark.parametrize("drift", ["permission-denied", "target-absent"])
@pytest.mark.parametrize("cleanup", ["normal", "ordinary", "cancellation"])
def test_removal_translates_genuine_transaction_conflict(
    drift: str, cleanup: str
) -> None:
    from pathlib import Path
    from runpy import run_path
    from types import MappingProxyType, SimpleNamespace

    from marketplace.discovery.application.saved_search_ports import (
        ConcurrentSavedSearchUpdateError,
        SavedSearchRemovalStageAck,
    )

    actor, versions, owner, requested_id, user, original, proposal, original_source = (
        _round2_owned_fixture()
    )
    source = SimpleNamespace(
        required_legal_versions=versions,
        users=original_source.users,
        removal_access_by_user=original_source.removal_access_by_user,
        saved_searches=original_source.saved_searches,
    )
    base = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "InMemorySavedSearchRemovalUnitOfWork"
    ]
    events: list[str] = []
    actual_conflicts: list[ConcurrentSavedSearchUpdateError] = []
    exit_primaries: list[object] = []
    cleanup_fault = (
        asyncio.CancelledError("synthetic cleanup diagnostic")
        if cleanup == "cancellation"
        else RuntimeError("synthetic cleanup diagnostic")
    )
    cleanup_fault.add_note("synthetic cleanup note")
    cleanup_faults: list[BaseException] = []

    class RecordingSession(base):
        async def __aenter__(self) -> Self:
            events.append("enter")
            return await super().__aenter__()

        async def stage_removal(
            self, expected: SavedSearch, replacement: SavedSearch
        ) -> SavedSearchRemovalStageAck:
            assert (expected, replacement) == (original, proposal)
            events.append("stage")
            result = await super().stage_removal(expected, replacement)
            assert result is SavedSearchRemovalStageAck.STAGED
            assert self._private_stage == (original, proposal)
            # Withdraw only own synthetic permission or remove own observation
            # from the *independent* current read-only fixture. No stored effect.
            if drift == "permission-denied":
                source.removal_access_by_user = MappingProxyType({owner: False})
            else:
                source.saved_searches = MappingProxyType({})
            return result

        async def commit(self) -> NoReturn:
            events.append("commit")
            try:
                await super().commit()
            except ConcurrentSavedSearchUpdateError as error:
                expected_message = (
                    "Saved search authority changed"
                    if drift == "permission-denied"
                    else "Saved search target changed"
                )
                assert error.args == (expected_message,)
                actual_conflicts.append(error)
                # Independent synthetic diagnostic contamination only, not a
                # fabricated conflict or change to its genuine provenance.
                error.args = ("synthetic contaminated transaction diagnostic",)
                error.add_note("synthetic conflict note")
                raise error from RuntimeError("synthetic conflict cause")
            pytest.fail("No actual current conflict was raised")

        async def rollback(self) -> None:
            events.append("rollback")
            return await super().rollback()

        async def __aexit__(self, *args: object) -> None:
            events.append("exit")
            exit_primaries.append(args[1])
            await super().__aexit__(*args)
            if cleanup != "normal":
                cleanup_faults.append(cleanup_fault)
                raise cleanup_fault from RuntimeError("synthetic cleanup cause")

    session = RecordingSession(source)

    def acquire() -> RecordingSession:
        events.append("factory")
        return session

    service = SavedSearchRemovalService(
        acquire, clock=lambda: cast(datetime, proposal.removed_at)
    )
    with pytest.raises(BaseException) as caught:
        asyncio.run(
            service.remove_saved_search(actor=actor, saved_search_id=requested_id)
        )
    assert events == ["factory", "enter", "stage", "commit", "exit", "rollback"]
    assert len(actual_conflicts) == 1 and exit_primaries == actual_conflicts
    assert len(cleanup_faults) == (0 if cleanup == "normal" else 1)
    assert (
        session._private_stage is None
        and session.rollbacks == 1
        and not session._active
    )
    assert (
        original_source.saved_searches[requested_id] is original
        and not original.is_removed
    )
    if cleanup == "cancellation":
        assert caught.value is cleanup_fault
        assert caught.value.args == ()
    else:
        assert type(caught.value) is ConcurrentSavedSearchUpdateError
        assert caught.value is not actual_conflicts[0]
        assert caught.value.args == (
            "Saved search removal conflicted with a concurrent update",
        )
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert not getattr(caught.value, "__notes__", ())


@pytest.mark.parametrize(
    "boundary", ["legal", "identity", "permission", "target", "clock", "stage-before"]
)
@pytest.mark.parametrize("fault_kind", ["ordinary", "untrusted-conflict-type"])
def test_removal_ordinary_dependency_failures(boundary: str, fault_kind: str) -> None:
    from pathlib import Path
    from runpy import run_path

    from marketplace.discovery.application.saved_search_ports import (
        ConcurrentSavedSearchUpdateError,
        SavedSearchUnavailableError,
    )

    actor, _, owner, requested_id, _, original, proposal, source = (
        _round2_owned_fixture()
    )
    base = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "InMemorySavedSearchRemovalUnitOfWork"
    ]
    fault = (
        RuntimeError("synthetic dependency diagnostic")
        if fault_kind == "ordinary"
        else ConcurrentSavedSearchUpdateError(
            "synthetic nontransaction dependency diagnostic"
        )
    )
    fault.add_note("synthetic dependency note")
    events: list[str] = []
    actual_faults: list[BaseException] = []
    primaries: list[object] = []

    def boundary_check(name: str) -> None:
        events.append(name)
        if name == boundary:
            actual_faults.append(fault)
            raise fault from RuntimeError("synthetic dependency cause")

    class RecordingSession(base):
        async def __aenter__(self) -> Self:
            events.append("enter")
            return await super().__aenter__()

        @property
        def required_legal_versions(self) -> RequiredLegalVersions:
            boundary_check("legal")
            return super().required_legal_versions

        async def get_by_telegram_user_id(
            self, lookup: TelegramUserId
        ) -> RegisteredUser | None:
            assert lookup == actor.telegram_user_id
            boundary_check("identity")
            return await super().get_by_telegram_user_id(lookup)

        async def can_remove_saved_searches(self, observed: UserId) -> bool:
            assert observed == owner
            boundary_check("permission")
            return await super().can_remove_saved_searches(observed)

        async def get_by_id(self, lookup: SavedSearchId) -> SavedSearch | None:
            assert lookup == requested_id
            boundary_check("target")
            return await super().get_by_id(lookup)

        async def stage_removal(
            self, expected: SavedSearch, replacement: SavedSearch
        ) -> NoReturn:
            assert (expected, replacement) == (original, proposal)
            boundary_check("stage-before")
            raise AssertionError("Synthetic stage fault must stop before staging")

        async def commit(self) -> NoReturn:
            events.append("unexpected-commit")
            raise AssertionError("Earlier dependency must stop")

        async def __aexit__(self, *args: object) -> None:
            events.append("exit")
            primaries.append(args[1])
            return await super().__aexit__(*args)

    session = RecordingSession(source)

    def acquire() -> RecordingSession:
        events.append("factory")
        return session

    def clock() -> datetime:
        boundary_check("clock")
        return cast(datetime, proposal.removed_at)

    service = SavedSearchRemovalService(acquire, clock=clock)
    with pytest.raises(Exception) as caught:
        asyncio.run(
            service.remove_saved_search(actor=actor, saved_search_id=requested_id)
        )
    ordered = [
        "factory",
        "enter",
        "legal",
        "identity",
        "permission",
        "target",
        "clock",
        "stage-before",
    ]
    assert events == [*ordered[: ordered.index(boundary) + 1], "exit"]
    assert actual_faults == [fault] and primaries == [fault]
    assert session._private_stage is None and session.rollbacks == 0
    assert source.saved_searches[requested_id] is original and not original.is_removed
    assert type(caught.value) is SavedSearchUnavailableError
    assert caught.value is not fault
    assert caught.value.args == ("Saved search operation unavailable",)
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert not getattr(caught.value, "__notes__", ())


@pytest.mark.parametrize(
    "case",
    [
        "invalid-stage-ack",
        "stage-after-fault",
        "commit-before-fault",
        "invalid-commit-ack",
        "validated-unavailable",
        "exit-after-fault",
        "rollback-before-ordinary",
        "rollback-after-ordinary",
        "rollback-before-cancellation",
        "rollback-after-cancellation",
    ],
)
def test_removal_failure_discards_actual_private_stage(case: str) -> None:
    from pathlib import Path
    from runpy import run_path

    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchRemovalStageAck,
        SavedSearchUnavailableError,
    )

    actor, _, _, requested_id, _, original, proposal, source = _round2_owned_fixture()
    base = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "InMemorySavedSearchRemovalUnitOfWork"
    ]
    events: list[str] = []
    accepted: list[object] = []
    actual_faults: list[BaseException] = []
    actual_unavailable: list[SavedSearchUnavailableError] = []
    primaries: list[object] = []
    fault = (
        asyncio.CancelledError("synthetic cleanup diagnostic")
        if case.endswith("cancellation")
        else RuntimeError("synthetic dependency diagnostic")
    )
    fault.add_note("synthetic diagnostic note")

    def inject_fault() -> NoReturn:
        actual_faults.append(fault)
        raise fault from RuntimeError("synthetic diagnostic cause")

    class RecordingSession(base):
        async def __aenter__(self) -> Self:
            events.append("enter")
            return await super().__aenter__()

        async def stage_removal(
            self, expected: SavedSearch, replacement: SavedSearch
        ) -> SavedSearchRemovalStageAck | None:
            events.append("stage")
            assert (expected, replacement) == (original, proposal)
            result = await super().stage_removal(expected, replacement)
            assert result is SavedSearchRemovalStageAck.STAGED
            assert self._private_stage == (original, proposal)
            accepted.append(self._private_stage)
            if case == "invalid-stage-ack":
                return None
            if case == "stage-after-fault":
                inject_fault()
            return result

        async def commit(self) -> None:
            events.append("commit")
            assert self._private_stage == (original, proposal)
            if case == "commit-before-fault":
                inject_fault()
            try:
                await super().commit()
            except SavedSearchUnavailableError as error:
                actual_unavailable.append(error)
                if case == "invalid-commit-ack":
                    # Controlled invalid marker only after actual nonpublishing
                    # revalidation. Never fabricate a committed receipt.
                    return None
                raise
            pytest.fail("Nonpublishing commit must fail closed")

        async def rollback(self) -> None:
            events.append("rollback")
            assert self._private_stage == (original, proposal)
            if case.startswith("rollback-before"):
                inject_fault()
            await super().rollback()
            assert self._private_stage is None
            if case.startswith("rollback-after"):
                inject_fault()

        async def __aexit__(self, *args: object) -> None:
            events.append("exit")
            primaries.append(args[1])
            await super().__aexit__(*args)
            if case == "exit-after-fault":
                inject_fault()

    session = RecordingSession(source)

    def acquire() -> RecordingSession:
        events.append("factory")
        return session

    service = SavedSearchRemovalService(
        acquire, clock=lambda: cast(datetime, proposal.removed_at)
    )
    with pytest.raises(BaseException) as caught:
        asyncio.run(
            service.remove_saved_search(actor=actor, saved_search_id=requested_id)
        )
    expect_commit = case not in {"invalid-stage-ack", "stage-after-fault"}
    assert events == [
        "factory",
        "enter",
        "stage",
        *(["commit"] if expect_commit else []),
        "exit",
        "rollback",
    ]
    assert accepted == [(original, proposal)] and len(primaries) == 1
    expect_actual_unavailable = expect_commit and case != "commit-before-fault"
    assert len(actual_unavailable) == int(expect_actual_unavailable)
    expect_fault = case in {
        "stage-after-fault",
        "commit-before-fault",
        "exit-after-fault",
    } or case.startswith("rollback-")
    assert actual_faults == ([fault] if expect_fault else [])
    assert source.saved_searches[requested_id] is original and not original.is_removed
    assert session.rollbacks == (0 if case.startswith("rollback-before") else 1)
    if case.endswith("cancellation"):
        assert caught.value is fault and caught.value.args == ()
    else:
        assert type(caught.value) is SavedSearchUnavailableError
        assert caught.value.args == ("Saved search operation unavailable",)
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert not getattr(caught.value, "__notes__", ())
    # Actual reached cleanup must clear local private state even if the
    # injected cleanup failed. Never call this failed session again.
    assert session._private_stage is None and not session._active, (
        session._private_stage,
        session._active,
        session._closed,
        session.rollbacks,
    )
    assert session._closed
    assert session._required_versions is None and session._observed_versions is None
    assert not any(
        (
            session._users,
            session._removal_access,
            session._records,
            session._observed_users,
            session._observed_removal_access,
            session._observed_records,
        )
    )


def _d1_recording_fixture(
    fixture: _OwnedFixture,
    *,
    cities: dict[CityId, CityCatalogEntry] | None = None,
    forbid_catalog: bool = False,
) -> SimpleNamespace:
    from pathlib import Path
    from runpy import run_path

    actor, versions, owner, requested_id, user, original, proposal, _ = fixture
    namespace = run_path(str(Path(__file__).with_name("in_memory.py")))
    store_type = namespace["InMemorySavedSearchStore"]
    catalog_access: list[str] = []

    class GuardedStore(store_type):
        catalog_guard = False

        def __getattribute__(self, name: str) -> object:
            if name == "cities" and self.catalog_guard:
                catalog_access.append(name)
                raise AssertionError("Removal must not access the city catalog")
            return super().__getattribute__(name)

    store = GuardedStore(
        users={actor.telegram_user_id: user},
        required_legal_versions=versions,
        access_by_user={owner: True},
        read_access_by_user={owner: True},
        removal_access_by_user={owner: True},
        saved_searches={requested_id: original},
        cities=cities,
    )
    if forbid_catalog:
        assert store.cities == cities
        store.catalog_guard = True
    probe = SimpleNamespace(
        namespace=namespace,
        store=store,
        fixture=fixture,
        catalog_access=catalog_access,
        stage_pairs=[],
        fresh=[],
        validated=[],
        commit_acks=[],
        unavailable=[],
        sessions=[],
        events=[],
        exit_args=[],
        stage_hook=None,
    )
    base = namespace["InMemorySavedSearchRemovalUnitOfWork"]

    class RecordingSession(base):
        async def __aenter__(self) -> Self:
            probe.events.append("enter")
            return await super().__aenter__()

        async def stage_removal(
            self, expected: SavedSearch, replacement: SavedSearch
        ) -> SavedSearchRemovalStageAck:
            probe.events.append("stage")
            assert expected is original and replacement == proposal
            marker = await super().stage_removal(expected, replacement)
            assert marker is SavedSearchRemovalStageAck.STAGED
            assert self._private_stage == (original, proposal)
            assert store.saved_searches[requested_id] is original
            probe.stage_pairs.append(self._private_stage)
            if probe.stage_hook is not None:
                await probe.stage_hook()
            return marker

        def _observe_current_authority(self) -> _CurrentAuthority:
            current = super()._observe_current_authority()
            probe.events.append("fresh-current")
            assert current == (versions, user, True, original)
            probe.fresh.append(current)
            return current

        def _validate_current_authority(self, current: _CurrentAuthority) -> None:
            super()._validate_current_authority(current)
            probe.events.append("validated-current-and-pair")
            assert self._private_stage == (original, proposal)
            probe.validated.append((current, self._private_stage))

        async def commit(self) -> SavedSearchRemovalCommitAck:
            probe.events.append("commit")
            try:
                marker = await super().commit()
            except SavedSearchUnavailableError as error:
                probe.unavailable.append(error)
                raise
            probe.commit_acks.append(marker)
            return marker

        async def __aexit__(self, *args: object) -> None:
            probe.events.append("exit")
            probe.exit_args.append(args)
            await super().__aexit__(*args)

    def acquire() -> RecordingSession:
        probe.events.append("factory")
        session = RecordingSession(store)
        probe.sessions.append(session)
        return session

    probe.service = SavedSearchRemovalService(
        cast(SavedSearchRemovalFactory, acquire),
        clock=lambda: cast(datetime, proposal.removed_at),
    )
    return probe


async def _d1_run_removal(
    probe: SimpleNamespace,
) -> tuple[object, SavedSearchUnavailableError | None]:
    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchUnavailableError,
    )

    actor, _, _, requested_id, _, _, _, _ = probe.fixture
    try:
        result = await probe.service.remove_saved_search(
            actor=actor, saved_search_id=requested_id
        )
    except SavedSearchUnavailableError as error:
        return None, error
    return result, None


def _d1_assert_actual_prerequisites(
    probe: SimpleNamespace, outcome: tuple[object, SavedSearchUnavailableError | None]
) -> None:
    _, versions, _, requested_id, user, original, proposal, _ = probe.fixture
    result, failure = outcome
    assert probe.events == [
        "factory",
        "enter",
        "stage",
        "commit",
        "fresh-current",
        "validated-current-and-pair",
        "exit",
    ]
    assert len(probe.sessions) == 1
    assert probe.stage_pairs == [(original, proposal)]
    assert probe.fresh == [(versions, user, True, original)]
    assert probe.validated == [((versions, user, True, original), (original, proposal))]
    session = probe.sessions[0]
    assert session._private_stage is None and not session._active and session._closed
    assert not original.is_removed and original.alerts_enabled
    assert probe.catalog_access == []
    if failure is not None:
        # This is actual observed nonpublication, not fabricated receipt.
        assert type(failure) is SavedSearchUnavailableError
        assert failure.args == ("Saved search operation unavailable",)
        assert failure.__cause__ is None and failure.__context__ is None
        assert not getattr(failure, "__notes__", ())
        assert result is None and probe.commit_acks == []
        assert len(probe.unavailable) == 1 and len(probe.exit_args) == 1
        assert probe.exit_args[0][1] is probe.unavailable[0]
        assert session.rollbacks == 1
        assert probe.store.saved_searches[requested_id] is original


def _d1_assert_committed(
    probe: SimpleNamespace, outcome: tuple[object, SavedSearchUnavailableError | None]
) -> None:
    _, _, _, requested_id, _, original, proposal, _ = probe.fixture
    result, failure = outcome
    # Genuine D1 RED is the missing committed effect after proven prerequisites,
    # before any expectations about the future receipt or committed state.
    actual = probe.store.saved_searches[requested_id]
    assert actual == proposal, (
        actual.is_removed,
        actual is original,
        probe.events,
        type(failure).__name__,
        probe.commit_acks,
    )
    assert actual.is_removed and not actual.alerts_enabled
    assert actual.criteria == original.criteria and actual.name == original.name
    assert result is True and failure is None
    assert len(probe.commit_acks) == 1
    assert probe.commit_acks[0] is SavedSearchRemovalCommitAck.COMMITTED
    assert probe.exit_args == [(None, None, None)]
    assert probe.sessions[0].rollbacks == 0
    assert getattr(probe.sessions[0], "_committed", False) is True


def test_authorized_removal_commits_exactly_once() -> None:
    fixture = _round4_current_pair_fixture()
    probe = _d1_recording_fixture(fixture)
    outcome = asyncio.run(_d1_run_removal(probe))
    _d1_assert_actual_prerequisites(probe, outcome)
    _d1_assert_committed(probe, outcome)


@pytest.mark.parametrize("status", ["retired", "merged"])
def test_removal_of_invalidated_search_needs_no_catalog(status: str) -> None:
    from dataclasses import replace
    from uuid import UUID

    from marketplace.discovery.domain.location import (
        CityCatalogEntry,
        CityId,
        CityStatus,
    )

    actor, versions, owner, requested_id, user, original, proposal, source = (
        _round4_current_pair_fixture()
    )
    city = CityId(UUID(int=20))
    target_city = CityId(UUID(int=21))
    entry = CityCatalogEntry(
        city,
        "RU",
        "Synthetic",
        "Synthetic region",
        CityStatus(status.upper()),
        target_city if status == "merged" else None,
    )
    original = replace(original, criteria=SavedSearchCriteria(city_id=city))
    proposal = original.remove(
        owner_user_id=owner, removed_at=cast(datetime, proposal.removed_at)
    )
    fixture = (actor, versions, owner, requested_id, user, original, proposal, source)
    probe = _d1_recording_fixture(fixture, cities={city: entry}, forbid_catalog=True)
    outcome = asyncio.run(_d1_run_removal(probe))
    _d1_assert_actual_prerequisites(probe, outcome)
    assert original.criteria.city_id == city and entry.status is not CityStatus.ACTIVE
    _d1_assert_committed(probe, outcome)


def test_removal_preserves_unrelated_concurrent_commits() -> None:
    from uuid import UUID

    from marketplace.discovery.domain.criteria import KeywordFilter

    fixture = _round4_current_pair_fixture()
    actor, versions, owner, requested_id, user, original, _, _ = fixture
    probe = _d1_recording_fixture(fixture)
    unrelated = SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=88)),
        owner_user_id=owner,
        criteria=SavedSearchCriteria(keyword=KeywordFilter("separate fixture")),
        created_at=original.created_at,
    )
    independent_commits: list[SavedSearch] = []

    async def independent_creation() -> None:
        # Existing independently authorized local in-memory creation UoW,
        # same synthetic owner, unrelated target. No external persistence.
        creation = probe.namespace["InMemorySavedSearchUnitOfWork"](probe.store)
        async with creation:
            assert creation.required_legal_versions == versions
            assert (
                await creation.identity_lookup.get_by_telegram_user_id(
                    actor.telegram_user_id
                )
                is user
            )
            assert await creation.access_policy.can_create_saved_search(owner) is True
            await creation.saved_searches.add(unrelated)
            await creation.commit()
            assert creation.commits == 1
        assert probe.store.saved_searches[unrelated.saved_search_id] is unrelated
        assert probe.store.saved_searches[requested_id] is original
        independent_commits.append(unrelated)

    probe.stage_hook = independent_creation
    outcome = asyncio.run(_d1_run_removal(probe))
    _d1_assert_actual_prerequisites(probe, outcome)
    assert independent_commits == [unrelated]
    assert probe.store.saved_searches[unrelated.saved_search_id] is unrelated
    assert set(probe.store.saved_searches) == {requested_id, unrelated.saved_search_id}
    _d1_assert_committed(probe, outcome)


async def _await_removal_barrier(
    barrier: Awaitable[object],
    workers: tuple[asyncio.Task[object], ...],
    *,
    timeout: float,
) -> None:
    barrier_task = asyncio.ensure_future(barrier)
    try:
        done, _ = await asyncio.wait(
            (barrier_task, *workers),
            timeout=timeout,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if barrier_task in done:
            barrier_task.result()
            return
        for worker in workers:
            if worker in done:
                worker.result()
                raise AssertionError("Worker completed before its barrier")
        raise TimeoutError("Worker did not reach its barrier")
    finally:
        if not barrier_task.done():
            barrier_task.cancel()
            await asyncio.wait_for(
                asyncio.gather(barrier_task, return_exceptions=True), timeout=timeout
            )


async def _cleanup_removal_workers(
    workers: tuple[asyncio.Task[object], ...],
    releases: tuple[asyncio.Event, ...],
    *,
    timeout: float,
) -> None:
    for release in releases:
        release.set()
    for worker in workers:
        if not worker.done():
            worker.cancel()
    await asyncio.wait_for(
        asyncio.gather(*workers, return_exceptions=True), timeout=timeout
    )


@pytest.mark.parametrize("ordering", ["reader-first", "removal-first"])
def test_removal_commit_orderings_preserve_snapshot_isolation(ordering: str) -> None:
    fixture = _round4_current_pair_fixture()
    _, _, _, requested_id, _, original, proposal, _ = fixture
    probe = _d1_recording_fixture(fixture)

    async def scenario() -> None:
        staged = asyncio.Event()
        release = asyncio.Event()
        reader = probe.namespace["InMemorySavedSearchUnitOfWork"]
        snapshots: list[tuple[str, SavedSearch | None]] = []

        async def pause() -> None:
            staged.set()
            await asyncio.wait_for(release.wait(), timeout=2)

        async def collect_after(
            task: asyncio.Task[tuple[object, SavedSearchUnavailableError | None]],
        ) -> tuple[object, SavedSearchUnavailableError | None]:
            release.set()
            result = await asyncio.wait_for(task, timeout=2)
            async with reader(probe.store) as fresh:
                snapshots.append(
                    ("fresh", await fresh.saved_searches.get_by_id(requested_id))
                )
            return result

        probe.stage_hook = pause
        if ordering == "reader-first":
            async with reader(probe.store) as earlier:
                snapshots.append(
                    ("before", await earlier.saved_searches.get_by_id(requested_id))
                )
                task = asyncio.create_task(_d1_run_removal(probe))
                try:
                    await _await_removal_barrier(staged.wait(), (task,), timeout=2)
                    assert probe.store.saved_searches[requested_id] is original
                    snapshots.append(
                        (
                            "private-stage",
                            await earlier.saved_searches.get_by_id(requested_id),
                        )
                    )
                    outcome = await collect_after(task)
                    snapshots.append(
                        (
                            "earlier-after",
                            await earlier.saved_searches.get_by_id(requested_id),
                        )
                    )
                finally:
                    await _cleanup_removal_workers((task,), (release,), timeout=2)
            assert snapshots[0] == ("before", original)
            assert snapshots[1] == ("private-stage", original)
            assert snapshots[3] == ("earlier-after", original)
            fresh_value = snapshots[2][1]
        else:
            task = asyncio.create_task(_d1_run_removal(probe))
            try:
                await _await_removal_barrier(staged.wait(), (task,), timeout=2)
                assert probe.store.saved_searches[requested_id] is original
                outcome = await collect_after(task)
            finally:
                await _cleanup_removal_workers((task,), (release,), timeout=2)
            assert snapshots[0][0] == "fresh"
            fresh_value = snapshots[0][1]
        _d1_assert_actual_prerequisites(probe, outcome)
        if outcome[1] is not None:
            assert fresh_value is original
        _d1_assert_committed(probe, outcome)
        assert fresh_value == proposal

    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["before-exit", "after-exit"])
@pytest.mark.parametrize("operation", ["enter", "stage", "commit", "rollback", "get"])
def test_committed_removal_rejects_transaction_reuse(
    phase: str, operation: str
) -> None:
    fixture = _round4_current_pair_fixture()
    _, _, _, requested_id, _, original, proposal, _ = fixture
    probe = _d1_recording_fixture(fixture)
    factory = probe.namespace["InMemorySavedSearchRemovalUnitOfWork"]

    async def verify() -> None:
        session = factory(probe.store)
        await session.__aenter__()
        try:
            await _round2_observe_owned(session, fixture)
            assert (
                await session.stage_removal(original, proposal)
                is SavedSearchRemovalStageAck.STAGED
            )
            assert await session.commit() is SavedSearchRemovalCommitAck.COMMITTED
            assert session._committed and not session._active
            assert session._private_stage is None and session.rollbacks == 0
            assert probe.store.saved_searches[requested_id] == proposal
            if phase == "after-exit":
                await session.__aexit__(None, None, None)
                assert session._closed
            before = dict(probe.store.saved_searches)
            with pytest.raises(RuntimeError) as caught:
                if operation == "enter":
                    await session.__aenter__()
                elif operation == "stage":
                    await session.stage_removal(original, proposal)
                elif operation == "commit":
                    await session.commit()
                elif operation == "rollback":
                    await session.rollback()
                else:
                    await session.saved_searches.get_by_id(requested_id)
            assert type(caught.value) is RuntimeError
            assert session._committed and not session._active
            assert session._private_stage is None and session.rollbacks == 0
            assert probe.store.saved_searches == before
            assert probe.store.saved_searches[requested_id] is before[requested_id]
        finally:
            if not session._closed:
                await session.__aexit__(None, None, None)
        assert session._closed and session.rollbacks == 0

    asyncio.run(verify())


@pytest.mark.parametrize("which", ["get", "list"])
def test_removed_search_is_excluded_from_actual_owner_reads(which: str) -> None:
    from uuid import UUID

    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchNotFoundError,
    )
    from marketplace.discovery.application.saved_search_reads import (
        SavedSearchReadService,
    )
    from marketplace.discovery.domain.criteria import KeywordFilter

    fixture = _round4_current_pair_fixture()
    actor, _, owner, requested_id, _, original, proposal, _ = fixture
    probe = _d1_recording_fixture(fixture)
    unrelated = SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=81)),
        owner_user_id=owner,
        criteria=SavedSearchCriteria(keyword=KeywordFilter("unrelated fixture")),
        created_at=original.created_at,
    )
    probe.store.saved_searches[unrelated.saved_search_id] = unrelated
    base = probe.namespace["InMemorySavedSearchUnitOfWork"]

    async def verify() -> None:
        captured = asyncio.Event()
        release = asyncio.Event()
        read_sessions: list[object] = []

        class EarlierReadSession(base):
            async def __aenter__(self) -> Self:
                entered = await super().__aenter__()
                assert self._saved_searches_snapshot[requested_id] is original
                captured.set()
                await asyncio.wait_for(release.wait(), timeout=2)
                return entered

        def earlier_factory() -> EarlierReadSession:
            session = EarlierReadSession(probe.store)
            read_sessions.append(session)
            return session

        earlier = SavedSearchReadService(earlier_factory)
        fresh = SavedSearchReadService(lambda: base(probe.store))
        task = asyncio.create_task(
            earlier.get_saved_search(actor=actor, saved_search_id=requested_id)
            if which == "get"
            else earlier.list_saved_searches(actor=actor)
        )
        try:
            await _await_removal_barrier(captured.wait(), (task,), timeout=2)
            outcome = await asyncio.wait_for(_d1_run_removal(probe), timeout=2)
            _d1_assert_actual_prerequisites(probe, outcome)
            _d1_assert_committed(probe, outcome)
            release.set()
            observed = await asyncio.wait_for(task, timeout=2)
        finally:
            await _cleanup_removal_workers((task,), (release,), timeout=2)
        assert len(read_sessions) == 1
        if which == "get":
            assert not isinstance(observed, tuple)
            assert observed.saved_search_id == requested_id
            with pytest.raises(SavedSearchNotFoundError) as caught:
                await fresh.get_saved_search(actor=actor, saved_search_id=requested_id)
            assert caught.value.args == ("Saved search not found",)
            assert caught.value.__cause__ is None and caught.value.__context__ is None
        else:
            assert isinstance(observed, tuple)
            assert {view.saved_search_id for view in observed} == {
                requested_id,
                unrelated.saved_search_id,
            }
            current = await fresh.list_saved_searches(actor=actor)
            assert [view.saved_search_id for view in current] == [
                unrelated.saved_search_id
            ]
        unrelated_view = await fresh.get_saved_search(
            actor=actor, saved_search_id=unrelated.saved_search_id
        )
        assert unrelated_view.saved_search_id == unrelated.saved_search_id
        assert probe.store.saved_searches[requested_id] == proposal
        assert probe.store.saved_searches[unrelated.saved_search_id] is unrelated

    asyncio.run(verify())


@pytest.mark.parametrize("ordering", ["create-first", "remove-first"])
@pytest.mark.parametrize("candidate_kind", ["equivalent", "unique"])
def test_removal_releases_creation_quota_and_duplicate_membership(
    ordering: str, candidate_kind: str
) -> None:
    from uuid import UUID

    from marketplace.discovery.application.saved_search_service import (
        SavedSearchService,
    )
    from marketplace.discovery.domain.criteria import KeywordFilter
    from marketplace.discovery.domain.saved_search import (
        MAX_ACTIVE_SAVED_SEARCHES_PER_OWNER,
        DuplicateSavedSearchError,
        SavedSearchQuotaExceededError,
    )

    fixture = _round4_current_pair_fixture()
    actor, versions, owner, requested_id, _, original, proposal, _ = fixture
    probe = _d1_recording_fixture(fixture)
    for n in range(2, MAX_ACTIVE_SAVED_SEARCHES_PER_OWNER + 1):
        extra = SavedSearch.create(
            saved_search_id=SavedSearchId(UUID(int=100 + n)),
            owner_user_id=owner,
            criteria=SavedSearchCriteria(
                keyword=KeywordFilter(f"separate fixture {n}")
            ),
            created_at=original.created_at,
        )
        probe.store.saved_searches[extra.saved_search_id] = extra
    base = probe.namespace["InMemorySavedSearchUnitOfWork"]
    new_id = SavedSearchId(UUID(int=90))
    criteria = (
        original.criteria
        if candidate_kind == "equivalent"
        else SavedSearchCriteria(keyword=KeywordFilter("brand new fixture"))
    )
    creation = SavedSearchService(
        lambda: base(probe.store),
        required_legal_versions=versions,
        clock=lambda: cast(datetime, proposal.removed_at),
        id_generator=lambda: new_id,
    )
    before = dict(probe.store.saved_searches)
    assert len(before) == MAX_ACTIVE_SAVED_SEARCHES_PER_OWNER
    expected_error = (
        DuplicateSavedSearchError
        if candidate_kind == "equivalent"
        else SavedSearchQuotaExceededError
    )

    async def verify() -> None:
        if ordering == "create-first":
            with pytest.raises(expected_error):
                await creation.create_saved_search(
                    actor=actor,
                    criteria=criteria.to_search_criteria(),
                    name="Replacement fixture",
                )
            assert (
                probe.store.saved_searches == before
                and new_id not in probe.store.saved_searches
            )
        outcome = await _d1_run_removal(probe)
        _d1_assert_actual_prerequisites(probe, outcome)
        _d1_assert_committed(probe, outcome)
        assert (
            sum(not r.is_removed for r in probe.store.saved_searches.values())
            == MAX_ACTIVE_SAVED_SEARCHES_PER_OWNER - 1
        )
        view = await creation.create_saved_search(
            actor=actor,
            criteria=criteria.to_search_criteria(),
            name="Replacement fixture",
        )
        assert view.saved_search_id == new_id
        created = probe.store.saved_searches[new_id]
        assert created.owner_user_id == owner and not created.is_removed
        assert created.canonical_key == criteria_to_key
        assert probe.store.saved_searches[requested_id] == proposal
        assert all(
            probe.store.saved_searches[key] is record
            for key, record in before.items()
            if key != requested_id
        )
        assert (
            sum(not r.is_removed for r in probe.store.saved_searches.values())
            == MAX_ACTIVE_SAVED_SEARCHES_PER_OWNER
        )
        assert (
            len(probe.store.saved_searches) == MAX_ACTIVE_SAVED_SEARCHES_PER_OWNER + 1
        )
        with pytest.raises(DuplicateSavedSearchError):
            await creation.create_saved_search(
                actor=actor, criteria=criteria.to_search_criteria()
            )
        with pytest.raises(SavedSearchQuotaExceededError):
            await creation.create_saved_search(
                actor=actor,
                criteria=SavedSearchCriteria(
                    keyword=KeywordFilter("another unique fixture")
                ).to_search_criteria(),
            )
        assert probe.store.saved_searches[new_id] is created

    from marketplace.discovery.domain.saved_search import canonical_criteria_key

    criteria_to_key = canonical_criteria_key(criteria)
    asyncio.run(verify())


def _persistence_fault_fixture() -> SimpleNamespace:
    """Shared real D1 fixture for synthetic fault wrappers, no external state."""
    fixture = _round4_current_pair_fixture()
    probe = _d1_recording_fixture(fixture)
    return SimpleNamespace(
        fixture=fixture,
        store=probe.store,
        namespace=probe.namespace,
        stages=[],
        commit_attempts=[],
        validations=[],
        actual_acks=[],
        exits=[],
        faults=[],
        sessions=[],
        supplied=[],
    )


def _persistence_fault_service(
    probe: SimpleNamespace,
    session_type: type,
) -> SavedSearchRemovalService:
    _, _, _, _, _, _, proposal, _ = probe.fixture

    def acquire() -> object:
        session = session_type(probe.store)
        probe.sessions.append(session)
        return session

    return SavedSearchRemovalService(
        cast(SavedSearchRemovalFactory, acquire),
        clock=lambda: cast(datetime, proposal.removed_at),
    )


@pytest.mark.parametrize("persistence", ["before", "after"])
@pytest.mark.parametrize("marker_kind", ["none", "bool", "stage-marker"])
def test_invalid_commit_ack_preserves_actual_persistence_outcome(
    persistence: str, marker_kind: str
) -> None:
    probe = _persistence_fault_fixture()
    actor, versions, _, requested_id, user, original, proposal, _ = probe.fixture
    base = probe.namespace["InMemorySavedSearchRemovalUnitOfWork"]
    invalid: object = {
        "none": None,
        "bool": True,
        "stage-marker": SavedSearchRemovalStageAck.STAGED,
    }[marker_kind]

    class FaultingSession(base):
        async def stage_removal(
            self, expected: SavedSearch, replacement: SavedSearch
        ) -> SavedSearchRemovalStageAck:
            marker = await super().stage_removal(expected, replacement)
            assert marker is SavedSearchRemovalStageAck.STAGED
            probe.stages.append(self._private_stage)
            return marker

        def _validate_current_authority(self, current: _CurrentAuthority) -> None:
            super()._validate_current_authority(current)
            probe.validations.append((current, self._private_stage))

        async def commit(self) -> object:
            probe.commit_attempts.append(None)
            if persistence == "before":
                # Complete the actual current validation without executing
                # the write, then inject only a malformed acknowledgment.
                current = self._observe_current_authority()
                self._validate_current_authority(current)
                assert probe.store.saved_searches[requested_id] is original
            else:
                marker = await super().commit()
                assert marker is SavedSearchRemovalCommitAck.COMMITTED
                probe.actual_acks.append(marker)
                assert probe.store.saved_searches[requested_id] == proposal
            probe.supplied.append(invalid)
            return invalid

        async def __aexit__(self, *args: object) -> None:
            probe.exits.append(args)
            await super().__aexit__(*args)

    service = _persistence_fault_service(probe, FaultingSession)
    with pytest.raises(SavedSearchUnavailableError) as caught:
        asyncio.run(
            service.remove_saved_search(actor=actor, saved_search_id=requested_id)
        )
    assert caught.value.args == ("Saved search operation unavailable",)
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert not getattr(caught.value, "__notes__", ())
    assert probe.stages == [(original, proposal)]
    assert probe.commit_attempts == [None] and probe.supplied[0] is invalid
    assert probe.validations == [
        ((versions, user, True, original), (original, proposal))
    ]
    assert len(probe.exits) == 1 and len(probe.sessions) == 1
    session = probe.sessions[0]
    assert session._private_stage is None and not session._active and session._closed
    if persistence == "before":
        assert probe.actual_acks == []
        assert not session._committed and session.rollbacks == 1
        assert probe.store.saved_searches[requested_id] is original
    else:
        assert probe.actual_acks == [SavedSearchRemovalCommitAck.COMMITTED]
        assert session._committed and session.rollbacks == 0
        assert probe.store.saved_searches[requested_id] == proposal


@pytest.mark.parametrize(
    "persistence",
    [
        "before",
        "after",
        "before-cancellation",
        "after-cancellation",
        "before-conflict",
        "after-conflict",
    ],
)
def test_removal_ambiguous_commit_and_fresh_recovery(persistence: str) -> None:
    from marketplace.discovery.application.saved_search_ports import (
        ConcurrentSavedSearchUpdateError,
        SavedSearchNotFoundError,
    )
    from marketplace.discovery.application.saved_search_reads import (
        SavedSearchReadService,
    )

    probe = _persistence_fault_fixture()
    actor, versions, _, requested_id, user, original, proposal, _ = probe.fixture
    base = probe.namespace["InMemorySavedSearchRemovalUnitOfWork"]
    cancellation = persistence.endswith("cancellation")
    write_conflict = persistence.endswith("conflict")
    fault = (
        asyncio.CancelledError("synthetic ambiguous cancellation")
        if cancellation
        else ConcurrentSavedSearchUpdateError("synthetic ambiguous conflict")
        if write_conflict
        else RuntimeError("synthetic ambiguous store outcome")
    )
    fault.add_note("synthetic ambiguity diagnostic")
    attempted_writes: list[tuple[SavedSearchId, SavedSearch]] = []
    observed_terminal: list[tuple[bool, bool, object]] = []
    terminal_checks: list[str] = []

    class AmbiguousOwnStore(dict[SavedSearchId, SavedSearch]):
        def __setitem__(self, key: SavedSearchId, value: SavedSearch) -> None:
            assert key == requested_id and value == proposal
            attempted_writes.append((key, value))
            if persistence.startswith("after"):
                super().__setitem__(key, value)
            raise fault from RuntimeError("synthetic store fault cause")

    probe.store.saved_searches = AmbiguousOwnStore(probe.store.saved_searches)

    class FaultingSession(base):
        async def stage_removal(
            self, expected: SavedSearch, replacement: SavedSearch
        ) -> SavedSearchRemovalStageAck:
            marker = await super().stage_removal(expected, replacement)
            assert marker is SavedSearchRemovalStageAck.STAGED
            probe.stages.append(self._private_stage)
            return marker

        def _validate_current_authority(self, current: _CurrentAuthority) -> None:
            super()._validate_current_authority(current)
            probe.validations.append((current, self._private_stage))

        async def commit(self) -> SavedSearchRemovalCommitAck:
            probe.commit_attempts.append(None)
            try:
                return await super().commit()
            except (RuntimeError, asyncio.CancelledError) as error:
                if not write_conflict:
                    assert error is fault
                probe.faults.append(error)
                ambiguous = getattr(self, "_ambiguous", False)
                observed_terminal.append((self._active, ambiguous, self._private_stage))
                # Test reuse only after the actual ambiguous terminal state
                # has been established; never retry the currently missing guard.
                if ambiguous and not self._active and self._private_stage is None:
                    with pytest.raises(RuntimeError):
                        await self.__aenter__()
                    terminal_checks.append("enter")
                    with pytest.raises(RuntimeError):
                        await self.stage_removal(original, proposal)
                    terminal_checks.append("stage")
                    with pytest.raises(RuntimeError):
                        await super().commit()
                    terminal_checks.append("commit")
                    with pytest.raises(RuntimeError):
                        await self.rollback()
                    terminal_checks.append("rollback")
                raise

        async def __aexit__(self, *args: object) -> None:
            probe.exits.append(args)
            await super().__aexit__(*args)

    service = _persistence_fault_service(probe, FaultingSession)

    async def verify() -> None:
        with pytest.raises(BaseException) as caught:
            await service.remove_saved_search(actor=actor, saved_search_id=requested_id)
        if cancellation:
            assert caught.value is fault and caught.value.args == ()
        elif not write_conflict:
            assert type(caught.value) is SavedSearchUnavailableError
            assert caught.value.args == ("Saved search operation unavailable",)
        assert caught.value.__cause__ is None and caught.value.__context__ is None
        assert not getattr(caught.value, "__notes__", ())
        assert probe.stages == [(original, proposal)]
        assert probe.validations == [
            ((versions, user, True, original), (original, proposal))
        ]
        assert attempted_writes == [(requested_id, proposal)]
        assert probe.commit_attempts == [None]
        if write_conflict:
            assert len(probe.faults) == 1
        else:
            assert probe.faults == [fault]
        assert len(probe.exits) == 1 and len(probe.sessions) == 1
        session = probe.sessions[0]
        assert (
            session._private_stage is None and not session._active and session._closed
        )
        fresh = SavedSearchReadService(
            lambda: probe.namespace["InMemorySavedSearchUnitOfWork"](probe.store)
        )
        if persistence.startswith("before"):
            assert probe.store.saved_searches[requested_id] is original
            recovered = await fresh.get_saved_search(
                actor=actor, saved_search_id=requested_id
            )
            assert recovered.saved_search_id == requested_id
        else:
            assert probe.store.saved_searches[requested_id] == proposal
            with pytest.raises(SavedSearchNotFoundError):
                await fresh.get_saved_search(actor=actor, saved_search_id=requested_id)
        # Exact failure is the missing terminal ambiguity transition and false
        # rollback accounting, not the existing safe outward outcome/recovery.
        assert observed_terminal == [(False, True, None)], (
            observed_terminal,
            session.rollbacks,
        )
        assert terminal_checks == ["enter", "stage", "commit", "rollback"]
        assert session.rollbacks == 0 and not session._committed
        assert len(attempted_writes) == 1
        if write_conflict:
            # Write-phase fault may have persisted; definitive conflict is unsafe.
            assert type(caught.value) is SavedSearchUnavailableError
            assert caught.value.args == ("Saved search operation unavailable",)

    asyncio.run(verify())


@pytest.mark.parametrize("cleanup", ["ordinary", "malformed-ack", "cancellation"])
def test_postcommit_cleanup_failure_preserves_effect(cleanup: str) -> None:
    probe = _persistence_fault_fixture()
    actor, versions, _, requested_id, user, original, proposal, _ = probe.fixture
    base = probe.namespace["InMemorySavedSearchRemovalUnitOfWork"]
    fault = (
        asyncio.CancelledError("synthetic postcommit cleanup fault")
        if cleanup == "cancellation"
        else RuntimeError("synthetic postcommit cleanup fault")
    )
    fault.add_note("synthetic postcommit diagnostic")

    class FaultingSession(base):
        async def stage_removal(
            self, expected: SavedSearch, replacement: SavedSearch
        ) -> SavedSearchRemovalStageAck:
            marker = await super().stage_removal(expected, replacement)
            assert marker is SavedSearchRemovalStageAck.STAGED
            probe.stages.append(self._private_stage)
            return marker

        def _validate_current_authority(self, current: _CurrentAuthority) -> None:
            super()._validate_current_authority(current)
            probe.validations.append((current, self._private_stage))

        async def commit(self) -> SavedSearchRemovalCommitAck:
            probe.commit_attempts.append(None)
            marker = await super().commit()
            assert marker is SavedSearchRemovalCommitAck.COMMITTED
            probe.actual_acks.append(marker)
            assert probe.store.saved_searches[requested_id] == proposal
            return marker

        async def __aexit__(self, *args: object) -> object:
            probe.exits.append(args)
            await super().__aexit__(*args)
            assert self._committed and self.rollbacks == 0
            assert probe.store.saved_searches[requested_id] == proposal
            if cleanup == "malformed-ack":
                probe.supplied.append(False)
                return False
            probe.faults.append(fault)
            raise fault from RuntimeError("synthetic cleanup cause")

    service = _persistence_fault_service(probe, FaultingSession)
    with pytest.raises(BaseException) as caught:
        asyncio.run(
            service.remove_saved_search(actor=actor, saved_search_id=requested_id)
        )
    assert probe.stages == [(original, proposal)]
    assert probe.validations == [
        ((versions, user, True, original), (original, proposal))
    ]
    assert probe.commit_attempts == [None] and probe.actual_acks == [
        SavedSearchRemovalCommitAck.COMMITTED
    ]
    assert probe.exits == [(None, None, None)]
    assert len(probe.sessions) == 1
    session = probe.sessions[0]
    assert session._committed and session._closed and not session._active
    assert session._private_stage is None and session.rollbacks == 0
    assert probe.store.saved_searches[requested_id] == proposal
    if cleanup == "cancellation":
        assert caught.value is fault and caught.value.args == ()
    else:
        assert type(caught.value) is SavedSearchUnavailableError
        assert caught.value.args == ("Saved search operation unavailable",)
    if cleanup == "malformed-ack":
        assert probe.supplied == [False] and probe.faults == []
    else:
        assert probe.faults == [fault] and probe.supplied == []
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert not getattr(caught.value, "__notes__", ())


@pytest.mark.parametrize("first", [0, 1])
def test_competing_removals_and_stale_snapshots(first: int) -> None:
    from uuid import UUID

    from marketplace.discovery.application.saved_search_ports import (
        ConcurrentSavedSearchUpdateError,
    )
    from marketplace.discovery.domain.criteria import KeywordFilter

    fixture = _round4_current_pair_fixture()
    actor, versions, owner, requested_id, user, original, proposal, _ = fixture
    probe = _d1_recording_fixture(fixture)
    base = probe.namespace["InMemorySavedSearchRemovalUnitOfWork"]
    unrelated = SavedSearch.create(
        saved_search_id=SavedSearchId(UUID(int=91)),
        owner_user_id=owner,
        criteria=SavedSearchCriteria(
            keyword=KeywordFilter("unrelated concurrent fixture")
        ),
        created_at=original.created_at,
    )

    async def verify() -> None:
        staged = [asyncio.Event(), asyncio.Event()]
        released = [asyncio.Event(), asyncio.Event()]
        accepted: list[tuple[int, object]] = []
        commits: list[int] = []
        receipts: list[int] = []
        sessions: dict[int, PausingSession] = {}

        class PausingSession(base):
            def __init__(self, index: int) -> None:
                super().__init__(probe.store)
                self.index = index

            async def stage_removal(
                self, expected: SavedSearch, replacement: SavedSearch
            ) -> SavedSearchRemovalStageAck:
                marker = await super().stage_removal(expected, replacement)
                assert marker is SavedSearchRemovalStageAck.STAGED
                assert self._private_stage == (original, proposal)
                accepted.append((self.index, self._private_stage))
                staged[self.index].set()
                await asyncio.wait_for(released[self.index].wait(), timeout=2)
                return marker

            async def commit(self) -> SavedSearchRemovalCommitAck:
                commits.append(self.index)
                marker = await super().commit()
                assert marker is SavedSearchRemovalCommitAck.COMMITTED
                receipts.append(self.index)
                return marker

        def service_for(index: int) -> SavedSearchRemovalService:
            def acquire() -> PausingSession:
                session = PausingSession(index)
                sessions[index] = session
                return session

            return SavedSearchRemovalService(
                cast(SavedSearchRemovalFactory, acquire),
                clock=lambda: cast(datetime, proposal.removed_at),
            )

        tasks = [
            asyncio.create_task(
                service_for(i).remove_saved_search(
                    actor=actor, saved_search_id=requested_id
                )
            )
            for i in range(2)
        ]
        try:
            await _await_removal_barrier(
                asyncio.gather(*(event.wait() for event in staged)),
                tuple(tasks),
                timeout=2,
            )
            assert len(accepted) == 2 and {index for index, _ in accepted} == {0, 1}
            assert (
                commits == [] and probe.store.saved_searches[requested_id] is original
            )
            # Existing independently authorized local creation, same owner.
            async with probe.namespace["InMemorySavedSearchUnitOfWork"](
                probe.store
            ) as creation:
                assert creation.required_legal_versions == versions
                assert (
                    await creation.identity_lookup.get_by_telegram_user_id(
                        actor.telegram_user_id
                    )
                    is user
                )
                assert (
                    await creation.access_policy.can_create_saved_search(owner) is True
                )
                await creation.saved_searches.add(unrelated)
                await creation.commit()
                assert creation.commits == 1
            released[first].set()
            assert await asyncio.wait_for(tasks[first], timeout=2) is True
            assert probe.store.saved_searches[requested_id] == proposal
            second = 1 - first
            released[second].set()
            with pytest.raises(ConcurrentSavedSearchUpdateError) as caught:
                await asyncio.wait_for(tasks[second], timeout=2)
            assert caught.value.args == (
                "Saved search removal conflicted with a concurrent update",
            )
            assert caught.value.__cause__ is None and caught.value.__context__ is None
        finally:
            await _cleanup_removal_workers(tuple(tasks), tuple(released), timeout=2)
        assert commits == [first, 1 - first] and receipts == [first]
        assert sessions[first]._committed is True
        assert sessions[first].rollbacks == 0
        assert sessions[1 - first]._committed is False
        assert sessions[1 - first].rollbacks == 1
        assert all(session._closed for session in sessions.values())
        assert probe.store.saved_searches[requested_id] == proposal
        assert probe.store.saved_searches[unrelated.saved_search_id] is unrelated

    asyncio.run(verify())


@pytest.mark.parametrize(("valid", "malformed_raw"), [(1234, 1234.0), (1, True)])
def test_stage_lookup_rejects_detached_numeric_collision(
    valid: int, malformed_raw: object
) -> None:
    from pathlib import Path
    from runpy import run_path

    # Detached scalar wrappers only: no represented account, resource, or lookup.
    returned = TelegramUserId(valid)
    malformed = _incomplete_value(TelegramUserId, value=malformed_raw)
    assert returned == malformed and hash(returned) == hash(malformed)
    matches = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "_observed_lookup_matches"
    ]
    assert matches(1, returned, returned) is True
    assert matches(1, returned, malformed) is False


def test_removal_lookup_validates_key_before_empty_snapshot_observation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pathlib import Path
    from runpy import run_path

    from marketplace.discovery.application import saved_search_boundary_checks

    # A legitimate standalone ID and an empty nonpublishing observation probe.
    lookup = TelegramUserId(1234)
    source = SimpleNamespace(
        required_legal_versions=None,
        users={},
        removal_access_by_user={},
        saved_searches={},
    )
    factory = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "InMemorySavedSearchRemovalUnitOfWork"
    ]
    original_validator = saved_search_boundary_checks.validate_telegram_user_id
    events: list[str] = []

    def observe_validation(value: object) -> TelegramUserId:
        assert value is lookup
        validated = original_validator(value)
        events.append("validated")
        return validated

    def observe_empty(key: TelegramUserId) -> None:
        assert key is lookup
        events.append("empty-observation")
        return None

    monkeypatch.setattr(
        saved_search_boundary_checks, "validate_telegram_user_id", observe_validation
    )

    async def verify() -> None:
        async with factory(source) as session:
            session._users = SimpleNamespace(get=observe_empty, clear=lambda: None)
            assert await session.get_by_telegram_user_id(lookup) is None
            assert session._observed_users == {lookup: None}
            assert session._private_stage is None
            assert source.saved_searches == {}
            assert events == ["validated", "empty-observation"]

    asyncio.run(verify())


@pytest.mark.parametrize("drift", ["permission", "target"])
def test_failed_removal_commit_invalidates_lifecycle_before_fresh_recovery(
    drift: str,
) -> None:
    from dataclasses import replace

    from marketplace.discovery.application.saved_search_ports import (
        ConcurrentSavedSearchUpdateError,
    )

    fixture = _round4_current_pair_fixture()
    _, _, owner, requested_id, _, original, proposal, _ = fixture
    probe = _d1_recording_fixture(fixture)
    factory = probe.namespace["InMemorySavedSearchRemovalUnitOfWork"]

    async def verify() -> None:
        failed = factory(probe.store)
        async with failed:
            await _round2_observe_owned(failed, fixture)
            assert (
                await failed.stage_removal(original, proposal)
                is SavedSearchRemovalStageAck.STAGED
            )
            assert failed._private_stage == (original, proposal)
            current = original
            if drift == "permission":
                probe.store.removal_access_by_user[owner] = False
            else:
                current = replace(original, name="Independent own fixture edit")
                probe.store.saved_searches[requested_id] = current
            with pytest.raises(ConcurrentSavedSearchUpdateError) as caught:
                await failed.commit()
            assert type(caught.value) is ConcurrentSavedSearchUpdateError
            assert caught.value.args == (
                "Saved search authority changed"
                if drift == "permission"
                else "Saved search target changed",
            )
            assert caught.value.__cause__ is None and caught.value.__context__ is None
            assert probe.store.saved_searches[requested_id] is current
            assert not failed._committed
            # Nonpublishing lifecycle check only. Never retry a failed commit.
            invalidation = None
            try:
                failed._validate_commit_lifecycle()
            except RuntimeError as error:
                invalidation = error
            assert probe.store.saved_searches[requested_id] is current
        assert failed._closed and failed._private_stage is None
        assert failed.rollbacks == 1 and not failed._committed

        # Restore only this synthetic owner's independent current state after
        # closing the failed transaction, then start a genuinely fresh one.
        probe.store.removal_access_by_user[owner] = True
        probe.store.saved_searches[requested_id] = original
        fresh = factory(probe.store)
        assert fresh is not failed
        async with fresh:
            await _round2_observe_owned(fresh, fixture)
            assert (
                await fresh.stage_removal(original, proposal)
                is SavedSearchRemovalStageAck.STAGED
            )
            assert await fresh.commit() is SavedSearchRemovalCommitAck.COMMITTED
        assert fresh._committed and fresh.rollbacks == 0
        assert probe.store.saved_searches[requested_id] == proposal
        # Genuine RED: prior conflict left its private publication lifecycle valid.
        assert type(invalidation) is RuntimeError, (
            drift,
            "nonpublishing lifecycle validation accepted failed transaction",
            invalidation,
        )

    asyncio.run(verify())


@pytest.mark.parametrize("completion", ["success", "failure"])
def test_removal_barrier_reports_already_completed_worker(completion: str) -> None:
    async def verify() -> None:
        barrier = asyncio.Event()
        fault = RuntimeError("synthetic early worker fault")

        async def worker() -> None:
            if completion == "failure":
                raise fault

        task = asyncio.create_task(worker())
        try:
            completed = await asyncio.wait_for(
                asyncio.gather(task, return_exceptions=True), timeout=2
            )
            assert task.done() and not barrier.is_set()
            expected = RuntimeError if completion == "failure" else AssertionError
            with pytest.raises(expected) as caught:
                await _await_removal_barrier(barrier.wait(), (task,), timeout=0.1)
            if completion == "failure":
                assert completed == [fault] and caught.value is fault
            else:
                assert completed == [None]
                assert caught.value.args == ("Worker completed before its barrier",)
        finally:
            barrier.set()
            if not task.done():
                task.cancel()
            await asyncio.wait_for(
                asyncio.gather(task, return_exceptions=True), timeout=2
            )

    asyncio.run(verify())


def test_removal_barrier_accepts_observed_event() -> None:
    async def verify() -> None:
        barrier = asyncio.Event()
        release = asyncio.Event()

        async def worker() -> None:
            barrier.set()
            await asyncio.wait_for(release.wait(), timeout=2)

        task = asyncio.create_task(worker())
        try:
            await _await_removal_barrier(barrier.wait(), (task,), timeout=2)
            assert barrier.is_set() and not task.done()
        finally:
            release.set()
            if not task.done():
                task.cancel()
            await asyncio.wait_for(
                asyncio.gather(task, return_exceptions=True), timeout=2
            )

    asyncio.run(verify())


@pytest.mark.parametrize("check", ["released", "bounded"])
def test_removal_cleanup_releases_and_bounds_worker_join(
    check: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def verify() -> None:
        startup = asyncio.Event()
        release = asyncio.Event()
        deliberately_pending = asyncio.Event()
        terminated: list[None] = []
        observed_timeouts: list[float | None] = []
        original_wait_for = asyncio.wait_for

        async def worker() -> None:
            startup.set()
            try:
                await original_wait_for(deliberately_pending.wait(), timeout=2)
            finally:
                terminated.append(None)

        task = asyncio.create_task(worker())

        async def observe_timeout(future: object, timeout: float | None) -> object:
            observed_timeouts.append(timeout)
            return await original_wait_for(cast("Awaitable[object]", future), timeout)

        try:
            await original_wait_for(startup.wait(), timeout=2)
            assert not task.done() and not release.is_set()
            monkeypatch.setattr(asyncio, "wait_for", observe_timeout)
            # Even the historical unbounded inner join is bounded by the
            # test's outer deadline and a cancellation-cooperative worker.
            await original_wait_for(
                _cleanup_removal_workers((task,), (release,), timeout=2),
                timeout=2,
            )
            assert task.cancelled() and terminated == [None]
            if check == "released":
                assert release.is_set()
            else:
                assert observed_timeouts == [2]
        finally:
            release.set()
            deliberately_pending.set()
            if not task.done():
                task.cancel()
            await original_wait_for(
                asyncio.gather(task, return_exceptions=True), timeout=2
            )

    asyncio.run(verify())


@pytest.mark.parametrize(
    ("phase", "fault_kind"),
    [
        (phase, fault_kind)
        for phase in (
            "required_legal_versions",
            "users",
            "removal_access_by_user",
            "saved_searches",
        )
        for fault_kind in ("ordinary", "cancellation")
    ]
    + [
        (phase, fault_kind)
        for phase in ("replacement", "canonical")
        for fault_kind in ("validation", "ordinary", "cancellation")
    ]
    + [("immutable", "unavailable")],
)
def test_all_prepublication_removal_failures_invalidate_commit_lifecycle(
    phase: str, fault_kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pathlib import Path
    from runpy import run_path

    fixture = _round4_current_pair_fixture()
    _, _, _, requested_id, _, original, proposal, snapshot = fixture
    namespace = run_path(str(Path(__file__).with_name("in_memory.py")))
    factory = namespace["InMemorySavedSearchRemovalUnitOfWork"]
    observe_fields = (
        "required_legal_versions",
        "users",
        "removal_access_by_user",
        "saved_searches",
    )
    fault: BaseException | None = {
        "ordinary": RuntimeError("synthetic prepublication failure"),
        "cancellation": asyncio.CancelledError("synthetic prepublication cancellation"),
        "validation": SavedSearchValidationError("synthetic replacement rejection"),
        "unavailable": None,
    }[fault_kind]
    observations: list[str] = []
    validation_faults: list[str] = []

    class ReadOnlyFaultSource:
        def __init__(self) -> None:
            self.required_legal_versions = snapshot.required_legal_versions
            self.users = snapshot.users
            self.removal_access_by_user = snapshot.removal_access_by_user
            self.saved_searches = snapshot.saved_searches
            self.armed = False

        def __getattribute__(self, field: str) -> object:
            if field in observe_fields and object.__getattribute__(self, "armed"):
                observations.append(field)
                if phase == field:
                    assert fault is not None
                    raise fault
            return object.__getattribute__(self, field)

    source = ReadOnlyFaultSource()

    async def verify() -> None:
        failed = factory(source)
        async with failed:
            await _round2_observe_owned(failed, fixture)
            assert (
                await failed.stage_removal(original, proposal)
                is SavedSearchRemovalStageAck.STAGED
            )
            assert failed._private_stage == (original, proposal)
            assert snapshot.saved_searches[requested_id] is original
            source.armed = True
            try:
                with monkeypatch.context() as patch:
                    if phase in ("replacement", "canonical"):
                        validator_name = {
                            "replacement": "_validate_replacement_identity_binding",
                            "canonical": "_validate_canonical_removal_transition",
                        }[phase]
                        actual_namespace = (
                            factory._validate_current_authority.__globals__
                        )
                        actual_validator = actual_namespace[validator_name]

                        def fault_after_real_validation(*args: object) -> None:
                            actual_validator(*args)
                            validation_faults.append(phase)
                            assert fault is not None
                            raise fault

                        patch.setitem(
                            actual_namespace,
                            validator_name,
                            fault_after_real_validation,
                        )
                    expected_type = (
                        SavedSearchUnavailableError if fault is None else type(fault)
                    )
                    with pytest.raises(expected_type) as caught:
                        await failed.commit()
            finally:
                source.armed = False
            if fault is None:
                assert type(caught.value) is SavedSearchUnavailableError
                assert caught.value.args == ("Saved search operation unavailable",)
            else:
                assert caught.value is fault
            if phase in observe_fields:
                assert observations == list(
                    observe_fields[: observe_fields.index(phase) + 1]
                )
            else:
                assert observations == list(observe_fields)
            assert validation_faults == (
                [phase] if phase in ("replacement", "canonical") else []
            )
            assert failed._private_stage == (original, proposal)
            assert failed.rollbacks == 0 and not failed._committed
            assert snapshot.saved_searches[requested_id] is original
            # The old transaction is never retried. Inspect the nonpublishing
            # lifecycle check only after the actual fault and intact record.
            invalidation = None
            try:
                failed._validate_commit_lifecycle()
            except RuntimeError as error:
                invalidation = error
            assert snapshot.saved_searches[requested_id] is original
        assert failed._private_stage is None and failed._closed
        assert failed.rollbacks == 1 and not failed._committed

        # A fresh independently authorized local snapshot can still stage its
        # own transition. The source is intentionally nonpublishing.
        fresh = factory(source)
        async with fresh:
            await _round2_observe_owned(fresh, fixture)
            assert (
                await fresh.stage_removal(original, proposal)
                is SavedSearchRemovalStageAck.STAGED
            )
            assert fresh._private_stage == (original, proposal)
        assert fresh.rollbacks == 1 and not fresh._committed
        assert snapshot.saved_searches[requested_id] is original
        assert type(invalidation) is RuntimeError, (
            phase,
            fault_kind,
            "nonpublishing lifecycle accepted failed prepublication transaction",
            invalidation,
        )

    asyncio.run(verify())


@pytest.mark.parametrize("lifecycle", ["before-entry", "active-empty"])
def test_failed_empty_commit_marks_publication_lifecycle_invalid(
    lifecycle: str,
) -> None:
    from pathlib import Path
    from runpy import run_path

    source = SimpleNamespace(
        required_legal_versions=None,
        users={},
        removal_access_by_user={},
        saved_searches={},
    )
    factory = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "InMemorySavedSearchRemovalUnitOfWork"
    ]

    async def verify() -> None:
        session = factory(source)
        if lifecycle == "active-empty":
            await session.__aenter__()
        try:
            with pytest.raises(RuntimeError) as caught:
                await session.commit()
            assert type(caught.value) is RuntimeError
            assert caught.value.args == (
                "Private removal stage is missing"
                if lifecycle == "active-empty"
                else "Removal snapshot is not active for commit validation",
            )
            assert source.saved_searches == {} and session._private_stage is None
            assert session.rollbacks == 0 and not session._committed
            # Do not acquire or stage after the failed lifecycle operation.
            assert session._commit_failed is True
        finally:
            if session._active:
                await session.__aexit__(None, None, None)
        assert session.rollbacks == 0 and source.saved_searches == {}

    asyncio.run(verify())


@pytest.mark.parametrize("kind", ["permission", "target"])
def test_removal_observation_key_validator_rejects_detached_uuid_collision(
    kind: str,
) -> None:
    from uuid import UUID

    from marketplace.discovery.application.saved_search_validation import (
        validate_saved_search_id,
        validate_user_id,
    )

    class InexactUUID(UUID):
        pass

    # Detached wrappers only. No account, lookup dictionary, record, or store.
    wrapper = UserId if kind == "permission" else SavedSearchId
    validate = validate_user_id if kind == "permission" else validate_saved_search_id
    valid = wrapper(UUID(int=5))
    malformed = _incomplete_value(wrapper, value=InexactUUID(int=5))
    assert valid == malformed and hash(valid) == hash(malformed)
    assert validate(valid) is valid
    with pytest.raises(SavedSearchValidationError):
        validate(malformed)


@pytest.mark.parametrize("kind", ["permission", "target"])
@pytest.mark.parametrize("decision", ["observe", "deny"])
def test_removal_strict_validation_precedes_empty_permission_or_target_observation(
    kind: str, decision: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pathlib import Path
    from runpy import run_path
    from uuid import UUID

    from marketplace.discovery.application import saved_search_validation
    from marketplace.discovery.application.saved_search_ports import (
        SavedSearchAccessDeniedError,
    )

    # Legitimate detached key and empty observation probe only. No malformed
    # or foreign resource lookup is attempted, including in denial scenarios.
    lookup = UserId(UUID(int=5)) if kind == "permission" else SavedSearchId(UUID(int=5))
    source = SimpleNamespace(
        required_legal_versions=None,
        users={},
        removal_access_by_user={},
        saved_searches={},
    )
    factory = run_path(str(Path(__file__).with_name("in_memory.py")))[
        "InMemorySavedSearchRemovalUnitOfWork"
    ]
    attr = "validate_user_id" if kind == "permission" else "validate_saved_search_id"
    actual_validate = getattr(saved_search_validation, attr)
    events: list[str] = []
    injected_denials: list[None] = []

    def observe_validation(value: object) -> object:
        assert value is lookup
        validated = actual_validate(value)
        events.append("validated")
        if decision == "deny":
            injected_denials.append(None)
            raise SavedSearchValidationError("synthetic strict validation denial")
        return validated

    def observe_empty(key: object, default: object = None) -> object:
        assert key is lookup
        events.append("empty-observation")
        return default

    monkeypatch.setattr(saved_search_validation, attr, observe_validation)

    async def verify() -> None:
        async with factory(source) as session:
            empty = SimpleNamespace(get=observe_empty, clear=lambda: None)
            if kind == "permission":
                session._removal_access = empty
                observe = session.can_remove_saved_searches
                observations = session._observed_removal_access
            else:
                session._records = empty
                observe = session.get_by_id
                observations = session._observed_records
            failure = None
            result = None
            try:
                result = await observe(lookup)
            except Exception as error:
                failure = error
            assert session._private_stage is None and source.saved_searches == {}
            if decision == "observe":
                expected = False if kind == "permission" else None
                assert failure is None and result is expected
                assert observations == {lookup: expected}
                assert events == ["validated", "empty-observation"]
            else:
                expected_error = (
                    SavedSearchAccessDeniedError
                    if kind == "permission"
                    else SavedSearchValidationError
                )
                assert type(failure) is expected_error, (events, type(failure).__name__)
                assert failure is not None
                assert failure.args == (
                    "Removal permission observation is invalid"
                    if kind == "permission"
                    else "Target observation is invalid",
                )
                assert failure.__cause__ is None and failure.__context__ is None
                assert events == ["validated"] and injected_denials == [None]
                assert observations == {}

    asyncio.run(verify())
