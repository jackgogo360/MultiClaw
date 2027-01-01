"""Evolution (RSI harness) tables.

Revision ID: 20261231_0010
Revises: 20261231_0009
"""
import sqlalchemy as sa
from sqlalchemy.dialects.mysql import MEDIUMTEXT
from alembic import op

revision = "20261231_0010"
down_revision = "20261231_0009"
branch_labels = None
depends_on = None

from sqlalchemy import (
    BigInteger, CheckConstraint, Column, Float, ForeignKeyConstraint, Index, Integer, String, Table,
    UniqueConstraint,
)


def define_tables(metadata, uuid_type, payload_type):
    def scope():
        return [Column("tenant_id", uuid_type, nullable=False),
                Column("workspace_id", uuid_type, nullable=False)]

    def workspace_fk():
        return ForeignKeyConstraint(
            ["tenant_id", "workspace_id"], ["workspaces.tenant_id", "workspaces.id"],
            ondelete="RESTRICT", onupdate="RESTRICT")

    def child_fk(column, parent, parent_column):
        return ForeignKeyConstraint(
            ["tenant_id", "workspace_id", column],
            [f"{parent}.tenant_id", f"{parent}.workspace_id", f"{parent}.{parent_column}"],
            ondelete="RESTRICT", onupdate="RESTRICT")

    traces = Table("evolution_traces", metadata,
        Column("trace_id", uuid_type, primary_key=True), *scope(),
        Column("session_id", uuid_type, nullable=False),
        Column("run_id", uuid_type, nullable=False),
        Column("artifact_bundle_digest", String(80), nullable=False),
        Column("failure_signature", String(80), nullable=False),
        Column("trigger_kind", String(32), nullable=False),
        Column("verifier_level", String(8), nullable=False),
        Column("outcome_status", String(24), nullable=False),
        Column("online_tokens", BigInteger, nullable=False),
        Column("round_count", Integer, nullable=False),
        Column("redacted_summary_json", payload_type, nullable=False),
        Column("created_at", BigInteger, nullable=False),
        UniqueConstraint("tenant_id", "workspace_id", "trace_id"),
        ForeignKeyConstraint(
            ["tenant_id", "workspace_id", "session_id", "run_id"],
            ["agent_runs.tenant_id", "agent_runs.workspace_id", "agent_runs.session_id", "agent_runs.run_id"],
            ondelete="RESTRICT", onupdate="RESTRICT"),
        CheckConstraint("verifier_level IN ('L0','L1','L2','L3','L4')", name="trace_verifier_level"))
    proposals = Table("evolution_proposals", metadata,
        Column("proposal_id", uuid_type, primary_key=True), *scope(),
        Column("source_trace_id", uuid_type, nullable=False),
        Column("target_tier", String(8), nullable=False),
        Column("target_key", String(120), nullable=False),
        Column("failure_signature", String(80), nullable=False),
        Column("base_artifact_id", uuid_type, nullable=True),
        Column("base_digest", String(80), nullable=True),
        Column("candidate_digest", String(80), nullable=False),
        Column("patch_payload_json", payload_type, nullable=False),
        Column("rationale_redacted", payload_type, nullable=False),
        Column("status", String(24), nullable=False),
        Column("search_tokens", BigInteger, nullable=False, server_default="0"),
        Column("eval_tokens", BigInteger, nullable=False, server_default="0"),
        Column("estimated_cost", Float, nullable=True),
        Column("version", BigInteger, nullable=False),
        Column("created_at", BigInteger, nullable=False),
        Column("updated_at", BigInteger, nullable=False),
        UniqueConstraint("tenant_id", "workspace_id", "proposal_id"),
        child_fk("source_trace_id", "evolution_traces", "trace_id"), workspace_fk(),
        CheckConstraint("target_tier IN ('tier1','tier2','tier3a')", name="proposal_tier"),
        CheckConstraint(
            "status IN ('draft','verifying','verified','approved','active','rejected','failed','rolled_back')",
            name="proposal_status"),
        CheckConstraint("version >= 1", name="proposal_version"))
    verifications = Table("evolution_verifications", metadata,
        Column("verification_id", uuid_type, primary_key=True), *scope(),
        Column("proposal_id", uuid_type, nullable=False),
        Column("verifier_level", String(8), nullable=False),
        Column("replay_runs", Integer, nullable=False),
        Column("replay_passes", Integer, nullable=False),
        Column("regression_total", Integer, nullable=False),
        Column("regression_passes", Integer, nullable=False),
        Column("baseline_tokens_avg", Float, nullable=True),
        Column("candidate_tokens_avg", Float, nullable=True),
        Column("break_even_tasks", Float, nullable=True),
        Column("safety_checks_json", payload_type, nullable=False),
        Column("passed", Integer, nullable=False),
        Column("report_json", payload_type, nullable=False),
        Column("created_at", BigInteger, nullable=False),
        child_fk("proposal_id", "evolution_proposals", "proposal_id"),
        CheckConstraint("passed IN (0,1)", name="verification_passed"))
    artifacts = Table("evolution_artifacts", metadata,
        Column("artifact_id", uuid_type, primary_key=True), *scope(),
        Column("tier", String(8), nullable=False),
        Column("target_key", String(120), nullable=False),
        Column("artifact_version", Integer, nullable=False),
        Column("parent_artifact_id", uuid_type, nullable=True),
        Column("source_proposal_id", uuid_type, nullable=True),
        Column("content_payload", payload_type, nullable=False),
        Column("content_digest", String(80), nullable=False),
        Column("status", String(16), nullable=False),
        # Non-NULL only while active: enforces at most one active version per target.
        Column("active_slot", String(1), nullable=True),
        Column("hit_count", BigInteger, nullable=False, server_default="0"),
        Column("post_activation_successes", BigInteger, nullable=False, server_default="0"),
        Column("post_activation_failures", BigInteger, nullable=False, server_default="0"),
        Column("version", BigInteger, nullable=False),
        Column("created_at", BigInteger, nullable=False),
        Column("activated_at", BigInteger, nullable=True),
        Column("retired_at", BigInteger, nullable=True),
        UniqueConstraint("tenant_id", "workspace_id", "artifact_id"),
        UniqueConstraint("tenant_id", "workspace_id", "tier", "target_key", "artifact_version"),
        UniqueConstraint("tenant_id", "workspace_id", "tier", "target_key", "active_slot",
                         name="uq_evolution_artifacts_active"),
        child_fk("source_proposal_id", "evolution_proposals", "proposal_id"), workspace_fk(),
        CheckConstraint("tier IN ('tier1','tier2','tier3a')", name="artifact_tier"),
        CheckConstraint("status IN ('staged','active','retired','rolled_back')", name="artifact_status"),
        CheckConstraint("version >= 1", name="artifact_version_positive"))
    experiences = Table("evolution_experiences", metadata,
        Column("experience_id", uuid_type, primary_key=True), *scope(),
        Column("kind", String(24), nullable=False),
        Column("trigger_signature", String(80), nullable=False),
        Column("content_redacted", payload_type, nullable=False),
        Column("evidence_run_id", uuid_type, nullable=True),
        Column("verification_status", String(16), nullable=False),
        Column("confidence", Float, nullable=False),
        Column("utility_score", Float, nullable=False),
        Column("hit_count", BigInteger, nullable=False, server_default="0"),
        Column("success_count", BigInteger, nullable=False, server_default="0"),
        Column("failure_count", BigInteger, nullable=False, server_default="0"),
        Column("status", String(16), nullable=False),
        Column("version", BigInteger, nullable=False),
        Column("last_validated_at", BigInteger, nullable=True),
        Column("created_at", BigInteger, nullable=False),
        workspace_fk(),
        CheckConstraint("status IN ('active','retired','pending')", name="experience_status"),
        CheckConstraint("version >= 1", name="experience_version"))
    anchors = Table("evolution_eval_anchors", metadata,
        Column("anchor_id", uuid_type, primary_key=True), *scope(),
        Column("source_run_id", uuid_type, nullable=True),
        Column("task_digest", String(80), nullable=False),
        Column("task_prompt_redacted", payload_type, nullable=False),
        Column("verifier_command", payload_type, nullable=False),
        Column("expected_contract_json", payload_type, nullable=False),
        Column("domain_tag", String(48), nullable=False),
        Column("status", String(16), nullable=False),
        Column("created_at", BigInteger, nullable=False),
        UniqueConstraint("tenant_id", "workspace_id", "task_digest"), workspace_fk(),
        CheckConstraint("status IN ('active','retired')", name="anchor_status"))
    run_links = Table("evolution_run_links", metadata,
        Column("link_id", uuid_type, primary_key=True), *scope(),
        Column("run_id", uuid_type, nullable=False),
        # experience | artifact | bundle | signal
        Column("ref_kind", String(16), nullable=False),
        Column("ref_id", String(80), nullable=False),
        Column("created_at", BigInteger, nullable=False),
        UniqueConstraint("tenant_id", "workspace_id", "run_id", "ref_kind", "ref_id"), workspace_fk(),
        CheckConstraint("ref_kind IN ('experience','artifact','bundle','signal')", name="run_link_kind"))
    Index("ix_evolution_traces_signature", traces.c.tenant_id, traces.c.workspace_id,
          traces.c.failure_signature, traces.c.created_at)
    Index("ix_evolution_traces_run", traces.c.tenant_id, traces.c.workspace_id, traces.c.run_id)
    Index("ix_evolution_proposals_status", proposals.c.tenant_id, proposals.c.workspace_id,
          proposals.c.status, proposals.c.created_at)
    Index("ix_evolution_proposals_signature", proposals.c.tenant_id, proposals.c.workspace_id,
          proposals.c.failure_signature, proposals.c.created_at)
    Index("ix_evolution_verifications_proposal", verifications.c.tenant_id,
          verifications.c.workspace_id, verifications.c.proposal_id)
    Index("ix_evolution_experiences_trigger", experiences.c.tenant_id, experiences.c.workspace_id,
          experiences.c.trigger_signature)
    Index("ix_evolution_run_links_run", run_links.c.tenant_id, run_links.c.workspace_id, run_links.c.run_id)
    return {t.name: t for t in (traces, proposals, verifications, artifacts, experiences, anchors, run_links)}


def _tables():
    metadata = sa.MetaData(naming_convention={
        "uq": "uq_%(table_name)s_%(column_0_N_name)s",
        "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
        "pk": "pk_%(table_name)s",
        "ck": "ck_%(table_name)s_%(constraint_name)s",
    })
    # References are declared solely for FK compilation; these tables already exist.
    sa.Table("workspaces", metadata, *[sa.Column(name, sa.CHAR(36)) for name in ("tenant_id", "id")])
    sa.Table("agent_runs", metadata, *[
        sa.Column(name, sa.CHAR(36)) for name in ("tenant_id", "workspace_id", "session_id", "run_id")
    ])
    return define_tables(metadata, sa.CHAR(36), sa.Text().with_variant(MEDIUMTEXT(), "mysql"))


def upgrade():
    for table in _tables().values():
        if op.get_context().dialect.name == "mysql":
            table.dialect_options["mysql"]["engine"] = "InnoDB"
            table.dialect_options["mysql"]["charset"] = "utf8mb4"
        table.create(op.get_bind())


def downgrade():
    for name in reversed(list(_tables())):
        op.drop_table(name)
