"""Repository for user-related database operations."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, cast

from sqlalchemy import CursorResult, case, delete, exists, func, literal, select, tuple_, update

from src.core.enums import JobStatus, RefreshTokenRevocationReason, SubscriptionTier, UserRole
from src.db.models import GenerationJob, GenerationOutput, RefreshToken, User, UserImage

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession


class UserRepository:
    """Repository for user database operations.

    Provides data access methods for User and RefreshToken models.
    All methods are async and use the provided session for
    transaction management.
    """

    def __init__(self, session: AsyncSession) -> None:
        """Initialize repository with database session.

        Args:
            session: Async SQLAlchemy session.
        """
        self._session = session

    # -------------------------------------------------------------------------
    # User operations
    # -------------------------------------------------------------------------

    async def create_user(
        self,
        *,
        id: UUID,
        email: str,
        password_hash: str | None,
        product_id: str,
        display_name: str | None = None,
        email_verified_at: datetime | None = None,
    ) -> User:
        """Create a new user.

        Args:
            id: User ID.
            email: User email (must be unique within product).
            password_hash: Hashed password, or ``None`` for an OAuth-only account.
            product_id: Product the user is registering on.
            display_name: Optional display name.
            email_verified_at: Pre-verified timestamp (OAuth signup), else ``None``.

        Returns:
            Created User instance.
        """
        user = User(
            id=id,
            email=email.lower(),
            password_hash=password_hash,
            product_id=product_id,
            display_name=display_name,
            email_verified_at=email_verified_at,
        )
        self._session.add(user)
        await self._session.flush()
        return user

    async def get_user(self, user_id: UUID) -> User | None:
        """Get user by ID.

        Args:
            user_id: User ID.

        Returns:
            User if found, None otherwise.
        """
        return await self._session.get(User, user_id)

    async def get_user_by_email(self, email: str) -> User | None:
        """Get user by email.

        Args:
            email: User email.

        Returns:
            User if found, None otherwise.
        """
        result = await self._session.execute(select(User).where(User.email == email.lower()))
        return result.scalar_one_or_none()

    async def get_active_user(self, user_id: UUID) -> User | None:
        """Get active (non-deleted) user by ID.

        Args:
            user_id: User ID.

        Returns:
            User if found and active, None otherwise.
        """
        result = await self._session.execute(
            select(User).where(User.id == user_id, User.is_active == True)  # noqa: E712
        )
        return result.scalar_one_or_none()

    async def get_active_user_for_product(self, user_id: UUID, *, product_id: str) -> User | None:
        """Get an active account only when both its user id and product match."""
        result = await self._session.execute(
            select(User).where(
                User.id == user_id,
                User.product_id == product_id,
                User.is_active == True,  # noqa: E712
            )
        )
        return result.scalar_one_or_none()

    async def get_active_user_by_email(
        self,
        email: str,
        *,
        product_id: str,
    ) -> User | None:
        """Get the active user with this email on one product.

        ``product_id`` is required: accounts are product-scoped, so the same
        address may exist on several products and an unscoped lookup is
        ambiguous.

        Args:
            email: User email.
            product_id: Product the account belongs to.

        Returns:
            User if found and active, None otherwise.
        """
        result = await self._session.execute(
            select(User).where(
                User.email == email.lower(),
                User.is_active == True,  # noqa: E712
                User.product_id == product_id,
            )
        )
        return result.scalar_one_or_none()

    async def email_exists(
        self,
        email: str,
        *,
        product_id: str,
    ) -> bool:
        """Check if email is already registered by an active user on a product.

        Args:
            email: Email to check.
            product_id: Product to scope the check to (required — the same
                address may legitimately exist on another product).

        Returns:
            True if an active user with this email exists, False otherwise.
        """
        query = (
            select(func.count())
            .select_from(User)
            .where(
                User.email == email.lower(),
                User.is_active == True,  # noqa: E712
                User.product_id == product_id,
            )
        )
        result = await self._session.execute(query)
        return int(result.scalar() or 0) > 0

    async def update_user(
        self,
        user_id: UUID,
        *,
        password_hash: str | None = None,
        display_name: str | None = None,
        subscription_tier: str | None = None,
        is_active: bool | None = None,
        locale: str | None = None,
        age_verified_at: datetime | None = None,
        date_of_birth: date | None = None,
    ) -> User | None:
        """Update user fields. The email is not one of them: see ``User.email``.

        Args:
            user_id: User ID to update.
            password_hash: New password hash (optional).
            display_name: New display name (optional).
            subscription_tier: New subscription tier (optional).
            is_active: New active status (optional).
            locale: New locale (optional).
            age_verified_at: Timestamp to set on first verification (optional).
            date_of_birth: Date of birth to store (optional, write-once enforced upstream).

        Returns:
            Updated User if found, None otherwise.
        """
        user = await self.get_user(user_id)
        if user is None:
            return None

        if password_hash is not None:
            user.password_hash = password_hash
        if display_name is not None:
            user.display_name = display_name
        if subscription_tier is not None:
            user.subscription_tier = SubscriptionTier(subscription_tier)
        if is_active is not None:
            user.is_active = is_active
        if locale is not None:
            user.locale = locale
        if age_verified_at is not None:
            user.age_verified_at = age_verified_at
        if date_of_birth is not None:
            user.date_of_birth = date_of_birth

        user.updated_at = datetime.now(UTC)
        await self._session.flush()
        return user

    async def soft_delete_user(self, user_id: UUID) -> User | None:
        """Close a user's own account: inactive now, erased after ``ACCOUNT_ERASURE_DELAY_DAYS``.

        Only an active account gets ``closed_at``. One that is closed already keeps its first date,
        and one an admin deactivated is not erased because its user still had an access token.

        Args:
            user_id: User ID to deactivate.

        Returns:
            Updated User if found, None otherwise.
        """
        user = await self.get_user(user_id)
        if user is None:
            return None
        if user.is_active:
            user.is_active = False
            user.closed_at = datetime.now(UTC)
            await self._session.flush()
        return user

    async def mark_email_verified_once(self, user_id: UUID) -> tuple[User | None, bool]:
        """Mark an active user's email verified only if it was not already verified.

        Args:
            user_id: User to verify.

        Returns:
            The active user and whether this call changed the timestamp. The boolean is the
            atomic first-verification decision used for sign-up bonuses.
        """
        result = await self._session.execute(
            update(User)
            .where(
                User.id == user_id,
                User.is_active.is_(True),
                User.email_verified_at.is_(None),
            )
            .values(email_verified_at=datetime.now(UTC))
            .returning(User.id)
        )
        await self._session.flush()
        first_verified = result.scalar_one_or_none() is not None
        return await self.get_active_user(user_id), first_verified

    async def claim_unverified_email(self, user_id: UUID) -> bool:
        """Atomically mark the email verified AND clear the password, only if still unverified.

        ``UPDATE users SET email_verified_at = now, password_hash = NULL
        WHERE id = :id AND email_verified_at IS NULL``. The ``WHERE`` clause is
        the race guard: if a concurrent request verified the email first, no
        row changes and the password is left alone.

        Used when an OAuth provider proves inbox ownership for a same-email
        account that never verified it (pre-account-hijacking defence).

        Args:
            user_id: User to claim.

        Returns:
            True iff a row changed.
        """
        result = cast(
            "CursorResult[tuple[()]]",
            await self._session.execute(
                update(User)
                .where(User.id == user_id, User.email_verified_at.is_(None))
                .values(email_verified_at=datetime.now(UTC), password_hash=None)
                # "fetch": sync only rows the UPDATE really changed. The default
                # evaluates in Python against a possibly stale in-session User and
                # would show a cleared password even when the race was lost.
                .execution_options(synchronize_session="fetch")
            ),
        )
        await self._session.flush()
        return result.rowcount == 1

    async def lock_user_for_session_change(self, user_id: UUID) -> None:
        """Acquire an exclusive row lock on the user row (issue #142 G1).

        Serializes a bulk session revocation (logout-all, password change,
        deactivation, password reset, refresh-token reuse detection) against
        a concurrent refresh-token rotation for the same user. Without this,
        a rotation can read the pre-revocation epoch, mint a fresh
        refresh-token row, and commit before a bulk revocation's UPDATE
        (blocked only on the *old* row) takes its snapshot — that snapshot
        never sees the new row, so it survives a revocation meant to kill
        it.

        **Lock ordering is user row -> refresh-token row in every path that
        acquires both.** ``revoke_all_refresh_tokens`` below acquires this
        lock before its bulk UPDATE, and
        ``AuthService.refresh_tokens`` acquires it before
        ``get_refresh_token_by_hash_for_update``. Reversing the order in
        either path deadlocks against the other.

        Callers must hold this lock for the remainder of the transaction —
        it is released at commit/rollback, same as any other Postgres row
        lock. Returns nothing; the lock itself is the effect.

        Args:
            user_id: User whose row to lock.
        """
        await self._session.execute(select(User.id).where(User.id == user_id).with_for_update())

    async def lock_users_for_session_change(self, user_ids: Iterable[UUID]) -> None:
        """Lock several user rows in a deterministic (sorted) order.

        Handlers that lock the acting user and then write a row referencing
        a *different* user take a second lock on that user — explicitly
        (``UPDATE users``) or implicitly (a ``FOR KEY SHARE`` foreign-key
        check on INSERT). Two such requests with mirrored actor/target pairs
        form a lock cycle and Postgres aborts one as a deadlock. Locking the
        full set up front, ordered by UUID, means every request takes them
        in the same sequence and no cycle can form.

        Duplicates collapse; a single id behaves exactly like
        ``lock_user_for_session_change``. The user-row -> refresh-token-row
        ordering documented there still applies to all of these.

        Args:
            user_ids: Every user row the caller's transaction will touch —
                deduplicated and locked in ascending UUID order.
        """
        for user_id in sorted(set(user_ids)):
            await self.lock_user_for_session_change(user_id)

    async def lock_active_for_link(self, user_id: UUID, product_id: str) -> bool:
        """Share-lock the user row and say whether an external account may be linked to it.

        The caller writes its link in the **same transaction** and holds the lock until commit.

        **``FOR SHARE``, not ``FOR KEY SHARE``: that is what keeps a closed account without
        links.** The link's INSERT already takes ``FOR KEY SHARE`` on this row for its foreign
        key, and that does not conflict with the ``FOR NO KEY UPDATE`` held by account closure's
        ``UPDATE users SET is_active = false``. A link could then be written while a closure was
        still open, after the closure had deleted the user's links, and would survive it with
        usable tokens. ``FOR SHARE`` does conflict, so one of the two waits for the other:

        - closure first: this waits for its commit and then, under ``READ COMMITTED``, reads the
          committed row, which is inactive;
        - link first: the closure's ``UPDATE`` waits for the link's commit, so the ``DELETE`` of
          the links that follows it sees the new row.

        Lock order: **users row, then ``external_account_links`` row**, the order closure takes
        them in. Share locks do not conflict with each other, so this does not serialize two
        links of one user.

        Args:
            user_id: The user about to link an account.
            product_id: The product the link is for.

        Returns:
            True only when the row exists, is active and belongs to ``product_id``.
        """
        result = await self._session.execute(
            select(User.is_active, User.product_id)
            .where(User.id == user_id)
            .with_for_update(read=True)
        )
        row = result.one_or_none()
        if row is None:
            return False
        is_active, owner_product_id = row
        return is_active and owner_product_id == product_id

    async def revoke_all_refresh_tokens(self, user_id: UUID) -> int:
        """Revoke all active refresh tokens for a user.

        The single bulk-revocation primitive, reached through
        ``SessionTerminationService.terminate_all`` (logout-all, password
        change/reset, deactivation, refresh-token reuse detection, OAuth
        claim). Acquires ``lock_user_for_session_change`` itself (issue #142
        G1) so this bulk UPDATE is serialized against a concurrent
        refresh-token rotation for the same user and no caller can forget
        the lock — see that method's docstring for the lock-ordering rule.
        Only still-active rows are touched; every one is stamped
        ``revoked_at`` and ``revoked_reason=bulk_revocation`` (issue #142 B2)
        so a refresh that loses the race is reported as an ended session, not
        theft, while rows revoked earlier keep their original reason.

        Args:
            user_id: User whose tokens to revoke.

        Returns:
            Number of tokens revoked.
        """
        await self.lock_user_for_session_change(user_id)
        result = cast(
            "CursorResult[tuple[()]]",
            await self._session.execute(
                update(RefreshToken)
                .where(
                    RefreshToken.user_id == user_id,
                    RefreshToken.is_revoked == False,  # noqa: E712
                )
                .values(
                    is_revoked=True,
                    revoked_at=datetime.now(UTC),
                    revoked_reason=RefreshTokenRevocationReason.BULK_REVOCATION.value,
                )
            ),
        )
        await self._session.flush()
        return result.rowcount or 0

    # -------------------------------------------------------------------------
    # Refresh token operations
    # -------------------------------------------------------------------------

    async def create_refresh_token(
        self,
        *,
        id: UUID,
        user_id: UUID,
        token_hash: str,
        family_id: UUID,
        expires_at: datetime,
        product_id: str,
        user_agent: str | None = None,
        ip_address: str | None = None,
    ) -> RefreshToken:
        """Create a new refresh token.

        Args:
            id: Token ID.
            user_id: Owner user ID.
            token_hash: Hashed token value.
            family_id: Token family ID for rotation tracking.
            expires_at: Token expiration time.
            product_id: Product this token is scoped to.
            user_agent: Client user agent (optional).
            ip_address: Client IP address (optional).

        Returns:
            Created RefreshToken instance.
        """
        token = RefreshToken(
            id=id,
            user_id=user_id,
            token_hash=token_hash,
            family_id=family_id,
            expires_at=expires_at,
            product_id=product_id,
            user_agent=user_agent,
            ip_address=ip_address,
        )
        self._session.add(token)
        await self._session.flush()
        return token

    async def get_refresh_token_by_hash(self, token_hash: str) -> RefreshToken | None:
        """Get refresh token by its hash.

        Args:
            token_hash: SHA-256 hash of token.

        Returns:
            RefreshToken if found, None otherwise.
        """
        result = await self._session.execute(
            select(RefreshToken).where(RefreshToken.token_hash == token_hash)
        )
        return result.scalar_one_or_none()

    async def get_refresh_token_owner(self, token_hash: str) -> UUID | None:
        """Look up only the owning user_id for a refresh-token hash (issue #142 G1).

        Deliberately a scalar Core column select (``RefreshToken.user_id``),
        not a full ORM entity load. Loading a full ``RefreshToken`` here
        would populate the session's identity map with an object for this
        row; a later locked re-read
        (``get_refresh_token_by_hash_for_update``) would then return that
        *same, already-loaded* Python object rather than re-populating it
        from the freshly locked row — SQLAlchemy does not overwrite an
        already-identity-mapped object's attributes from a subsequent
        SELECT by default. That silently reintroduces a stale read exactly
        where G1 needs a fresh one: ``AuthService.refresh_tokens`` calls
        this to learn which user row to lock via
        ``lock_user_for_session_change`` *before* acquiring the
        refresh-token row lock, and must see the row's true state
        (possibly just revoked by a bulk revocation that won the lock
        race) once it does acquire it.

        Returns:
            The owning user_id, or None if no row matches this hash.
        """
        result = await self._session.execute(
            select(RefreshToken.user_id).where(RefreshToken.token_hash == token_hash)
        )
        return result.scalar_one_or_none()

    async def get_refresh_token_by_hash_for_update(self, token_hash: str) -> RefreshToken | None:
        """Same lookup as get_refresh_token_by_hash, but row-locked (issue #142 F2, G1).

        Only for the refresh-token *rotation* path (AuthService.refresh_tokens)
        — do not reuse for read-only lookups such as single-device logout,
        which don't need the lock and would pay unnecessary row-lock
        contention for no benefit. The caller must acquire
        ``lock_user_for_session_change`` for this token's owner *before*
        calling this method (lock ordering: user row -> refresh-token row —
        see that method's docstring); with that in place, this row-lock
        serializes rotation against revoke_all_refresh_tokens's bulk UPDATE: a
        concurrent bulk revocation either commits before this lock is
        acquired (so the caller observes is_revoked=True on the freshly
        locked row and takes the reuse-detection branch) or blocks until
        this transaction commits/rolls back. The row is intentionally read
        and re-checked from the same locked SELECT — no separate re-read
        query is needed.

        Args:
            token_hash: SHA-256 hash of token.

        Returns:
            RefreshToken if found, None otherwise.
        """
        result = await self._session.execute(
            select(RefreshToken).where(RefreshToken.token_hash == token_hash).with_for_update()
        )
        return result.scalar_one_or_none()

    async def get_valid_refresh_token(self, token_hash: str) -> RefreshToken | None:
        """Get a valid (non-revoked, non-expired) refresh token.

        Args:
            token_hash: SHA-256 hash of token.

        Returns:
            RefreshToken if valid, None otherwise.
        """
        now = datetime.now(UTC)
        result = await self._session.execute(
            select(RefreshToken).where(
                RefreshToken.token_hash == token_hash,
                RefreshToken.is_revoked == False,  # noqa: E712
                RefreshToken.expires_at > now,
            )
        )
        return result.scalar_one_or_none()

    async def revoke_refresh_token(
        self, token_id: UUID, *, reason: RefreshTokenRevocationReason
    ) -> bool:
        """Revoke a single refresh token, recording why (issue #142 B2).

        Args:
            token_id: Token ID to revoke.
            reason: Why this token is being revoked. Read by
                AuthService.refresh_tokens to distinguish a benign lost race
                against a bulk revocation
                (``RefreshTokenRevocationReason.BULK_REVOCATION``) from
                every other cause, which still triggers reuse-detection
                theft reporting.

        Returns:
            True if revoked, False if not found.
        """
        result = cast(
            "CursorResult[tuple[()]]",
            await self._session.execute(
                update(RefreshToken)
                .where(RefreshToken.id == token_id)
                .values(
                    is_revoked=True,
                    revoked_at=datetime.now(UTC),
                    revoked_reason=reason.value,
                )
            ),
        )
        return (result.rowcount or 0) > 0

    async def revoke_token_family(self, family_id: UUID) -> int:
        """Revoke all tokens in a family.

        Used when detecting potential token theft (reuse of revoked token)
        — the only caller of this method, so every row it touches is
        stamped ``revoked_reason=reuse_detected`` (issue #142 B2)
        unconditionally.

        Args:
            family_id: Token family ID.

        Returns:
            Number of tokens revoked.
        """
        result = cast(
            "CursorResult[tuple[()]]",
            await self._session.execute(
                update(RefreshToken)
                .where(
                    RefreshToken.family_id == family_id,
                    RefreshToken.is_revoked == False,  # noqa: E712
                )
                .values(
                    is_revoked=True,
                    revoked_at=datetime.now(UTC),
                    revoked_reason=RefreshTokenRevocationReason.REUSE_DETECTED.value,
                )
            ),
        )
        return result.rowcount or 0

    async def mark_reuse_detected(self, token_id: UUID) -> None:
        """Stamp an already-revoked token ``revoked_reason=reuse_detected``.

        Marks the replayed row itself as the "family handled" marker:
        ``revoke_token_family`` only touches still-active rows, so a family
        whose active token is already gone (logged out, expired) would
        otherwise leave nothing for ``family_reuse_detected`` to find.
        ``revoked_at`` is kept — the row was revoked when it was rotated.

        Args:
            token_id: ID of the replayed (already revoked) refresh token.
        """
        await self._session.execute(
            update(RefreshToken)
            .where(RefreshToken.id == token_id)
            .values(revoked_reason=RefreshTokenRevocationReason.REUSE_DETECTED.value)
        )

    async def family_reuse_detected(self, family_id: UUID) -> bool:
        """Whether reuse detection already handled this token family.

        Args:
            family_id: Token family ID.

        Returns:
            True if any row of the family is stamped ``reuse_detected``.
        """
        result = await self._session.execute(
            select(
                exists().where(
                    RefreshToken.family_id == family_id,
                    RefreshToken.revoked_reason
                    == RefreshTokenRevocationReason.REUSE_DETECTED.value,
                )
            )
        )
        return bool(result.scalar())

    async def cleanup_expired_tokens(self) -> int:
        """Delete expired tokens.

        Called by background cleanup task.

        Returns:
            Number of tokens deleted.
        """
        now = datetime.now(UTC)
        result = cast(
            "CursorResult[tuple[()]]",
            await self._session.execute(delete(RefreshToken).where(RefreshToken.expires_at < now)),
        )
        return result.rowcount or 0

    # -------------------------------------------------------------------------
    # Admin operations
    # -------------------------------------------------------------------------

    async def list_users(
        self,
        *,
        product_id: str | None = None,
        is_active: bool | None = None,
        role: str | None = None,
        email_contains: str | None = None,
        limit: int = 50,
        cursor_ts: datetime | None = None,
        cursor_id: UUID | None = None,
    ) -> Sequence[User]:
        """List users with optional filtering, excluding SYSTEM role users.

        Uses cursor-based (keyset) pagination with limit+1 fetch pattern.
        Caller checks ``len(result) > limit`` to determine ``has_more``.

        Args:
            product_id: When provided, filter by product.
            is_active: Filter by active status when not None.
            role: Filter by exact role value when not None.
            email_contains: Case-insensitive partial email match when not None.
            limit: Maximum number of results to return (fetch limit+1 for has_more).
            cursor_ts: ``created_at`` of the last item on the previous page.
            cursor_id: ``id`` of the last item on the previous page.

        Returns:
            Sequence of User instances matching the filters.
        """
        base = select(User).where(User.role != UserRole.SYSTEM.value)

        if product_id is not None:
            base = base.where(User.product_id == product_id)
        if is_active is not None:
            base = base.where(User.is_active == is_active)
        if role is not None:
            base = base.where(User.role == role)
        if email_contains is not None:
            pattern = f"%{email_contains}%"
            base = base.where(User.email.ilike(pattern))

        if cursor_ts is not None and cursor_id is not None:
            base = base.where(
                tuple_(User.created_at, User.id) < tuple_(literal(cursor_ts), literal(cursor_id))
            )

        result = await self._session.execute(
            base.order_by(User.created_at.desc(), User.id.desc()).limit(limit + 1)
        )
        return result.scalars().all()

    async def list_users_by_roles(
        self,
        product_id: str,
        roles: Sequence[str],
        limit: int = 500,
    ) -> Sequence[User]:
        """List active users matching any of the given roles in a product.

        Excludes SYSTEM role. Ordered: superadmin first, then admin, by created_at desc.
        """
        result = await self._session.execute(
            select(User)
            .where(
                User.product_id == product_id,
                User.role.in_(roles),
                User.role != UserRole.SYSTEM.value,
                User.is_active == True,  # noqa: E712
            )
            .order_by(
                case(
                    (User.role == UserRole.SUPERADMIN.value, 0),
                    (User.role == UserRole.ADMIN.value, 1),
                    else_=2,
                ),
                User.created_at.desc(),
            )
            .limit(limit)
        )
        return result.scalars().all()

    async def count_by_roles(
        self,
        product_id: str,
        roles: Sequence[str],
    ) -> int:
        """Count active users with any of the given roles in a product."""
        result = await self._session.execute(
            select(func.count(User.id)).where(
                User.product_id == product_id,
                User.role.in_(roles),
                User.is_active == True,  # noqa: E712
            )
        )
        return result.scalar_one()

    async def revoke_superadmin_if_not_last(
        self,
        user_id: UUID,
        product_id: str,
    ) -> bool:
        """Atomically demote a superadmin to user, only if they are NOT the last one.

        Uses SELECT FOR UPDATE on all active superadmins for this product to
        serialize concurrent revoke attempts. If only one superadmin row is locked,
        the revoke is aborted and returns False.

        Args:
            user_id: The superadmin to demote.
            product_id: Product scope.

        Returns:
            True if the role was changed, False if this was the last superadmin.
        """
        # Lock all active superadmin rows for this product
        result = await self._session.execute(
            select(User.id)
            .where(
                User.product_id == product_id,
                User.role == UserRole.SUPERADMIN.value,
                User.is_active == True,  # noqa: E712
            )
            .with_for_update()
        )
        locked_ids = [row[0] for row in result.all()]

        if len(locked_ids) <= 1:
            return False  # This is the last (or only) superadmin — abort

        # Safe to demote: update role
        await self._session.execute(
            update(User)
            .where(User.id == user_id)
            .values(role=UserRole.USER.value, updated_at=datetime.now(UTC))
        )
        return True

    async def update_user_admin(
        self,
        user_id: UUID,
        *,
        role: str | None = None,
        subscription_tier: str | None = None,
        is_active: bool | None = None,
        locale: str | None = None,
    ) -> User | None:
        """Update user fields as an admin operation.

        Uses a single UPDATE … RETURNING round-trip when there are changes.
        Returns the existing user unchanged when no fields are provided.

        Args:
            user_id: ID of the user to update.
            role: New role value (must not be UserRole.SYSTEM).
            subscription_tier: New subscription tier value.
            is_active: New active status.

        Returns:
            Updated (or unchanged) User, or None if user does not exist.

        Raises:
            ValueError: If role is set to UserRole.SYSTEM.
        """
        if role is not None and role == UserRole.SYSTEM.value:
            raise ValueError("Cannot set user role to SYSTEM")

        values: dict[str, object] = {}
        if role is not None:
            values["role"] = role
        if subscription_tier is not None:
            values["subscription_tier"] = subscription_tier
        if is_active is not None:
            values["is_active"] = is_active
        if locale is not None:
            values["locale"] = locale

        if not values:
            return await self.get_user(user_id)

        values["updated_at"] = datetime.now(UTC)

        result = await self._session.execute(
            update(User).where(User.id == user_id).values(**values).returning(User)
        )
        return result.scalar_one_or_none()

    # -------------------------------------------------------------------------
    # User statistics
    # -------------------------------------------------------------------------

    async def set_preferred_billing_account(
        self,
        user_id: UUID,
        account_type: str | None,
    ) -> User | None:
        """Set or clear the preferred billing account for a user.

        Returns the updated User, or None if not found.
        """
        result = await self._session.execute(
            update(User)
            .where(User.id == user_id)
            .values(preferred_billing_account=account_type, updated_at=datetime.now(UTC))
            .returning(User)
        )
        return result.scalar_one_or_none()

    async def get_preferred_billing_account(self, user_id: UUID) -> str | None:
        """Fetch only the preferred_billing_account field for a user.

        Returns the preference string, or None if not set or user not found.
        """
        result = await self._session.execute(
            select(User.preferred_billing_account).where(User.id == user_id)
        )
        row = result.one_or_none()
        return None if row is None else row[0]

    async def get_user_job_count(self, user_id: UUID) -> dict[str, int]:
        """Get generated-work usage counts by status for a user.

        Jobs hidden from the library still count here: these are usage
        statistics, not the user's jobs-history listing.

        Args:
            user_id: User ID.

        Returns:
            Dict with total, completed, failed counts.
        """
        query = (
            select(
                GenerationJob.status,
                func.count().label("count"),
            )
            .where(GenerationJob.user_id == user_id)
            .group_by(GenerationJob.status)
        )
        result = await self._session.execute(query)
        rows = result.all()

        total = 0
        completed = 0
        failed = 0

        for row in rows:
            status, count = row
            total += count
            if status == JobStatus.COMPLETED.value:
                completed = count
            elif status == JobStatus.FAILED.value:
                failed = count

        return {"total": total, "completed": completed, "failed": failed}

    async def get_user_output_count(self, user_id: UUID) -> int:
        """Get total output count for a user.

        Args:
            user_id: User ID.

        Returns:
            Total output count.
        """
        result = await self._session.execute(
            select(func.count())
            .select_from(GenerationOutput)
            .where(GenerationOutput.user_id == user_id)
        )
        return int(result.scalar() or 0)

    async def get_user_upload_count(self, user_id: UUID) -> int:
        """Get total upload count for a user.

        Args:
            user_id: User ID.

        Returns:
            Total upload count.
        """
        result = await self._session.execute(
            select(func.count()).select_from(UserImage).where(UserImage.user_id == user_id)
        )
        return int(result.scalar() or 0)

    async def get_user_storage_bytes(self, user_id: UUID) -> int:
        """Get total storage used by a user.

        Args:
            user_id: User ID.

        Returns:
            Total bytes used.
        """
        uploads_result = await self._session.execute(
            select(func.coalesce(func.sum(UserImage.size_bytes), 0)).where(
                UserImage.user_id == user_id
            )
        )
        uploads_bytes = int(uploads_result.scalar() or 0)

        outputs_result = await self._session.execute(
            select(func.coalesce(func.sum(GenerationOutput.size_bytes), 0)).where(
                GenerationOutput.user_id == user_id
            )
        )
        outputs_bytes = int(outputs_result.scalar() or 0)

        return uploads_bytes + outputs_bytes

    async def count_job_outputs(self, job_id: UUID) -> int:
        """Count outputs for a job.

        Args:
            job_id: Job ID.

        Returns:
            Output count.
        """
        result = await self._session.execute(
            select(func.count())
            .select_from(GenerationOutput)
            .where(GenerationOutput.job_id == job_id)
        )
        return int(result.scalar() or 0)
