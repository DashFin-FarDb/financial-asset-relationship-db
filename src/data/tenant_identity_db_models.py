"""Portable, additive tenant identity ledger definitions."""

from sqlalchemy import CheckConstraint, Column, ForeignKey, Integer, MetaData, String, Table, Text

TENANT_IDENTITY_TABLES = (
    "tenant_identity_registry",
    "tenant_identity_retirements",
    "tenant_identity_principals",
    "tenant_membership_grants",
    "tenant_membership_revocations",
)

metadata = MetaData()

tenant_registry = Table(
    TENANT_IDENTITY_TABLES[0],
    metadata,
    Column("tenant_id", String(36), primary_key=True),
    Column("registration_ref", Text, nullable=False, unique=True),
    CheckConstraint("length(trim(registration_ref)) > 0", name="ck_tenant_registration_ref"),
    CheckConstraint(
        "length(tenant_id) = 36 AND substr(tenant_id, 1, 4) = 'tid_' AND substr(tenant_id, 5) NOT GLOB '*[^0-9a-f]*'",
        name="ck_tenant_identity_id",
    ),
)
tenant_retirements = Table(
    TENANT_IDENTITY_TABLES[1],
    metadata,
    Column(
        "tenant_id", String(36), ForeignKey("tenant_identity_registry.tenant_id", ondelete="RESTRICT"), primary_key=True
    ),
    Column("retirement_ref", Text, nullable=False),
    CheckConstraint("length(trim(retirement_ref)) > 0", name="ck_tenant_retirement_ref"),
)
tenant_principals = Table(
    TENANT_IDENTITY_TABLES[2],
    metadata,
    Column("principal_id", String(32), primary_key=True),
    Column("account_id", Integer, ForeignKey("user_credentials.id", ondelete="RESTRICT"), unique=True),
    Column("credential_fingerprint", String(64), unique=True),
    Column("registration_ref", Text, nullable=False),
    CheckConstraint("length(trim(registration_ref)) > 0", name="ck_principal_registration_ref"),
    CheckConstraint("length(principal_id) = 32 AND principal_id NOT GLOB '*[^0-9a-f]*'", name="ck_tenant_principal_id"),
    CheckConstraint(
        "credential_fingerprint IS NULL OR (length(credential_fingerprint) = 64 AND credential_fingerprint NOT GLOB '*[^0-9a-f]*')",
        name="ck_tenant_fingerprint",
    ),
    CheckConstraint(
        "(account_id IS NOT NULL AND credential_fingerprint IS NULL) OR "
        "(account_id IS NULL AND credential_fingerprint IS NOT NULL)",
        name="ck_tenant_principal_kind",
    ),
)
tenant_grants = Table(
    TENANT_IDENTITY_TABLES[3],
    metadata,
    Column("grant_id", String(32), primary_key=True),
    Column(
        "tenant_id", String(36), ForeignKey("tenant_identity_registry.tenant_id", ondelete="RESTRICT"), nullable=False
    ),
    Column(
        "principal_id",
        String(32),
        ForeignKey("tenant_identity_principals.principal_id", ondelete="RESTRICT"),
        nullable=False,
    ),
    Column("grant_ref", Text, nullable=False),
    CheckConstraint("length(trim(grant_ref)) > 0", name="ck_tenant_grant_ref"),
    CheckConstraint("length(grant_id) = 32 AND grant_id NOT GLOB '*[^0-9a-f]*'", name="ck_tenant_grant_id"),
)
tenant_revocations = Table(
    TENANT_IDENTITY_TABLES[4],
    metadata,
    Column(
        "grant_id", String(32), ForeignKey("tenant_membership_grants.grant_id", ondelete="RESTRICT"), primary_key=True
    ),
    Column("revocation_ref", Text, nullable=False),
    CheckConstraint("length(trim(revocation_ref)) > 0", name="ck_tenant_revocation_ref"),
)

# Reference only. Installation never creates or changes the credential table.
Table("user_credentials", metadata, Column("id", Integer, primary_key=True))
