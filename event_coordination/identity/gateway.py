"""Adapter for trusted bot handlers; never pass user-supplied actor IDs here.

The transport must authenticate Telegram updates and supply their sender ID.
This module is not a webhook authenticator or a public RPC API.
"""

from datetime import date

from .admission import AdmissionPolicy, AdmissionService
from .authorization import AuthorizationError, AuthorizationService
from .models import Role
from .registration import RegistrationService
from .repository import IdentityRepository
from .scopes import ScopePolicy
from .consent import ConsentService, published_versions
from .parental import ParentalPolicyService, ElectronicParentalConsent
from ..validation import pagination


class IdentityGateway:
    def __init__(
        self,
        repository: IdentityRepository,
        *,
        policy: AdmissionPolicy,
        review_enabled: bool = False,
        grantable_roles: frozenset[Role] = frozenset(),
        scope_policy: ScopePolicy | None = None,
    ):
        if (
            repository.age_policy is None
            or not isinstance(policy, AdmissionPolicy)
        ):
            raise ValueError(
                "Explicit age and admission policies are required"
            )

        self._repository = repository
        self._policy = policy

        self._registration = RegistrationService(
            repository
        )

        self._authorization = AuthorizationService(
            repository,
            grantable_roles=grantable_roles,
            scope_policy=scope_policy,
        )

        self._admission = AdmissionService(
            repository,
            policy=policy,
            review_enabled=review_enabled,
        )

        self._consent = ConsentService(
            repository,
            policy=policy,
        )

        self._consent.ensure_policy()

        ParentalPolicyService(
            repository,
            policy=policy,
        ).ensure_policy()

        self._parental = ElectronicParentalConsent(
            repository,
            policy=policy,
            admission=self._admission,
        )

    @staticmethod
    def _validate_sender(sender_id: int) -> None:
        if type(sender_id) is not int or sender_id <= 0:
            raise AuthorizationError(
                "Invalid trusted sender ID"
            )

    def _own_id(self, sender_id: int) -> str:
        self._validate_sender(sender_id)

        with self._repository.transaction() as db:
            row = db.execute(
                """
                SELECT id
                FROM users
                WHERE telegram_user_id = ?
                """,
                (sender_id,),
            ).fetchone()

            if row is None:
                raise AuthorizationError(
                    "Unknown user"
                )

            return row["id"]

    def resolve_actor(self, sender_id: int, /) -> str:
        self._validate_sender(sender_id)

        return self._authorization.resolve_actor(
            sender_id
        )

    def start_registration(self, sender_id: int, /):
        self._validate_sender(sender_id)

        return self._registration.start_registration(
            sender_id
        )

    def get_my_profile(self, sender_id: int, /):
        return self._registration.get_profile(
            self._own_id(sender_id)
        )

    @staticmethod
    def _territory_label(
        territory_id: str,
        region: str,
        locality: str,
    ) -> str:
        """Return a human-readable territory label."""

        region = region.strip()
        locality = locality.strip()

        # Compatibility with previously saved KLADR records.
        if territory_id.startswith("kladr:"):
            code = territory_id.removeprefix("kladr:")

            suffix = f", КЛАДР {code})"

            if locality.endswith(suffix):
                locality = locality[
                    :-len(suffix)
                ].strip()

                name, separator, details = locality.rpartition(
                    " ("
                )

                if separator:
                    parts = details.split(", ")
                    locality = name

                    if len(parts) > 1:
                        locality += ", " + ", ".join(
                            parts[1:]
                        )

        return f"{region}, {locality}"

    def registration_catalogs(self):
        """Public registration choices, without user or chat data."""

        with self._repository.transaction() as db:
            territories = db.execute(
                """
                SELECT id, region, locality
                FROM territories
                ORDER BY region, locality
                """
            ).fetchall()

            directions = db.execute(
                """
                SELECT id, name
                FROM directions
                ORDER BY name
                """
            ).fetchall()

            territory_catalog = {
                row["id"]: self._territory_label(
                    row["id"],
                    row["region"],
                    row["locality"],
                )
                for row in territories
            }

            direction_catalog = {
                row["id"]: row["name"]
                for row in directions
            }

            return territory_catalog, direction_catalog

    def ensure_locality(
        self,
        code: str,
        region: str,
        locality: str,
    ) -> str:
        """Register or update a locality selected from KLADR."""

        if (
            not isinstance(code, str)
            or len(code) != 13
            or not code.isascii()
            or not code.isdigit()
            or not isinstance(region, str)
            or not region.strip()
            or not isinstance(locality, str)
            or not locality.strip()
        ):
            raise ValueError(
                "Invalid locality data"
            )

        if not code.endswith("00"):
            raise ValueError(
                "An active KLADR locality is required"
            )

        territory_id = f"kladr:{code}"

        region = region.strip()
        locality = locality.strip()

        with self._repository.transaction(write=True) as db:
            existing = db.execute(
                """
                SELECT id, region, locality
                FROM territories
                WHERE id = ?
                """,
                (territory_id,),
            ).fetchone()

            if (
                existing is not None
                and existing["region"] == region
                and existing["locality"] == locality
            ):
                return territory_id

            conflicting = db.execute(
                """
                SELECT id
                FROM territories
                WHERE region = ?
                  AND locality = ?
                  AND id <> ?
                """,
                (
                    region,
                    locality,
                    territory_id,
                ),
            ).fetchone()

            if conflicting is not None:
                raise ValueError(
                    "Another territory already has these details"
                )

            if existing is not None:
                db.execute(
                    """
                    UPDATE territories
                    SET region = ?,
                        locality = ?
                    WHERE id = ?
                    """,
                    (
                        region,
                        locality,
                        territory_id,
                    ),
                )

            else:
                db.execute(
                    """
                    INSERT INTO territories (
                        id,
                        region,
                        locality
                    )
                    VALUES (?, ?, ?)
                    """,
                    (
                        territory_id,
                        region,
                        locality,
                    ),
                )

        return territory_id

    def missing_my_consents(
        self,
        sender_id: int,
        /,
    ) -> tuple[str, ...]:

        user_id = self._own_id(sender_id)

        with self._repository.transaction() as db:
            accepted = {
                (
                    row["consent_type"],
                    row["version"],
                )
                for row in db.execute(
                    """
                    SELECT consent_type, version
                    FROM consents
                    WHERE user_id = ?
                      AND revoked_at IS NULL
                    """,
                    (user_id,),
                )
            }

            return tuple(
                kind
                for kind, version
                in published_versions(db).items()
                if (kind, version) not in accepted
            )

    def pending_registrations(
        self,
        sender_id: int,
        /,
        *,
        limit=10,
        offset=0,
    ):
        actor = self.resolve_actor(sender_id)

        pagination(limit, offset)

        with self._repository.transaction() as db:
            self._admission._require_reviewer(
                db,
                actor,
                "",
            )

            return [
                dict(row)
                for row in db.execute(
                    """
                    SELECT u.id, u.display_name
                    FROM users u
                    WHERE u.status = 'pending'
                      AND u.id <> ?
                    ORDER BY u.updated_at, u.id
                    LIMIT ? OFFSET ?
                    """,
                    (
                        actor,
                        limit,
                        offset,
                    ),
                )
            ]

    def pending_parental_reviews(
        self,
        sender_id: int,
        /,
        *,
        limit=10,
        offset=0,
    ):
        actor = self.resolve_actor(sender_id)

        pagination(limit, offset)

        with self._repository.transaction() as db:
            self._admission._require_reviewer(
                db,
                actor,
                "",
            )

            return [
                dict(row)
                for row in db.execute(
                    """
                    SELECT p.id, u.display_name
                    FROM parental_consents p

                    JOIN parental_invitations i
                        ON i.consent_id = p.id

                    JOIN users u
                        ON u.id = p.user_id

                    JOIN identity_parental_policy v
                        ON v.version = p.version

                    WHERE p.status = 'pending'
                      AND i.submitted_at IS NOT NULL
                      AND p.user_id <> ?
                      AND i.parent_sender <> ?

                    ORDER BY i.submitted_at, p.id
                    LIMIT ? OFFSET ?
                    """,
                    (
                        actor,
                        sender_id,
                        limit,
                        offset,
                    ),
                )
            ]

    def registration_review_details(
        self,
        sender_id: int,
        /,
        *,
        target_id: str,
    ):
        actor = self.resolve_actor(sender_id)

        with self._repository.transaction() as db:
            self._admission._require_reviewer(
                db,
                actor,
                target_id,
            )

            profile = self._registration._get_profile(
                db,
                target_id,
            )

            if profile.status != "pending":
                raise ValueError(
                    "Registration is no longer pending"
                )

            return profile

    def update_my_profile(
        self,
        sender_id: int,
        /,
        *,
        display_name: str,
        territory_id: str,
        birth_date: date,
        interests: tuple[str, ...],
        help_types: tuple[str, ...],
    ):
        if type(birth_date) is not date:
            raise ValueError(
                "Birth date is required"
            )

        return self._registration.update_profile(
            self._own_id(sender_id),
            display_name=display_name,
            territory_id=territory_id,
            birth_date=birth_date,
            interests=interests,
            help_types=help_types,
        )

    def accept_my_consent(
        self,
        sender_id: int,
        /,
        *,
        consent_type: str,
        version: str,
    ) -> None:
        versions = {
            "rules": self._policy.rules_version,
            "personal_data": self._policy.personal_data_version,
        }

        if (
            consent_type not in versions
            or version != versions[consent_type]
        ):
            raise ValueError(
                "Unknown or outdated consent version"
            )

        self._consent.accept(
            self._own_id(sender_id),
            consent_type,
            version,
        )

    def withdraw_my_consent(
        self,
        sender_id: int,
        /,
        *,
        consent_type: str,
    ) -> bool:
        return self._consent.withdraw(
            self._own_id(sender_id),
            consent_type,
        )

    def submit_my_registration(
        self,
        sender_id: int,
        /,
    ):
        return self._registration.submit_registration(
            self._own_id(sender_id),
            rules_version=self._policy.rules_version,
            personal_data_version=self._policy.personal_data_version,
        )

    def submit_my_parental_consent(
        self,
        sender_id: int,
        /,
    ) -> str:
        self._validate_sender(sender_id)

        return self._admission.submit_parental_consent(
            sender_id
        )

    def issue_parental_invitation(
        self,
        sender_id: int,
        /,
    ):
        return self._parental.issue(sender_id)

    def open_parental_form(
        self,
        sender_id: int,
        /,
        *,
        token: str,
    ):
        return self._parental.form(
            sender_id,
            token,
        )

    def submit_parental_form(
        self,
        sender_id: int,
        /,
        *,
        token: str,
        version: str,
        relationship: str,
        confirms_guardianship: bool,
        accepts_participation: bool,
        accepts_data_terms: bool,
    ):
        return self._parental.submit(
            sender_id,
            token,
            version=version,
            relationship=relationship,
            confirms_guardianship=confirms_guardianship,
            accepts_participation=accepts_participation,
            accepts_data_terms=accepts_data_terms,
        )

    def get_parental_review_details(
        self,
        sender_id: int,
        /,
        *,
        consent_id: str,
    ):
        return self._parental.review_details(
            self.resolve_actor(sender_id),
            consent_id,
        )

    def approve_registration(
        self,
        sender_id: int,
        /,
        *,
        target_id: str,
        reason: str,
    ):
        return self._admission.approve_registration(
            self.resolve_actor(sender_id),
            target_id,
            reason=reason,
        )

    def reject_registration(
        self,
        sender_id: int,
        /,
        *,
        target_id: str,
        reason: str,
    ):
        return self._admission.reject_registration(
            self.resolve_actor(sender_id),
            target_id,
            reason=reason,
        )

    def review_parental_consent(
        self,
        sender_id: int,
        /,
        *,
        consent_id: str,
        approved: bool,
        reason: str,
        verification_method: str | None = None,
        verification_ref: str | None = None,
    ):
        return self._admission.review_parental_consent(
            self.resolve_actor(sender_id),
            consent_id,
            approved=approved,
            reason=reason,
            verification_method=verification_method,
            verification_ref=verification_ref,
        )

    def revoke_parental_consent(
        self,
        sender_id: int,
        /,
        *,
        consent_id: str,
        reason: str,
    ):
        return self._admission.revoke_parental_consent(
            self.resolve_actor(sender_id),
            consent_id,
            reason=reason,
        )

    def revoke_access(
        self,
        sender_id: int,
        /,
        *,
        target_id: str,
        reason: str,
    ):
        return self._admission.revoke_access(
            self.resolve_actor(sender_id),
            target_id,
            reason=reason,
        )

    def grant_role(
        self,
        sender_id: int,
        /,
        *,
        target_id: str,
        role: Role,
        scope_id: str = "",
        reason: str,
    ):
        return self._authorization.grant_role(
            self.resolve_actor(sender_id),
            target_id,
            role,
            scope_id=scope_id,
            reason=reason,
        )

    def revoke_role(
        self,
        sender_id: int,
        /,
        *,
        target_id: str,
        role: Role,
        scope_id: str = "",
        reason: str,
    ):
        return self._authorization.revoke_role(
            self.resolve_actor(sender_id),
            target_id,
            role,
            scope_id=scope_id,
            reason=reason,
        )

    def list_my_roles(
        self,
        sender_id: int,
        /,
    ):
        actor = self.resolve_actor(sender_id)

        return self._authorization.list_roles(
            actor,
            actor,
        )