"""Serialize workspace imports against durable run occupancy and record their receipts."""

from alembic import op

revision = "0038_workspace_import"
down_revision = "0037_execution_clock"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE agent_hub_workspace_imports (
            id uuid PRIMARY KEY,
            tenant_id uuid NOT NULL REFERENCES agent_hub_tenants(id) ON DELETE CASCADE,
            actor_id uuid NOT NULL,
            conversation_id varchar(128) NOT NULL,
            project_id varchar(64) NOT NULL,
            workspace_session_id varchar(64) NOT NULL,
            idempotency_key varchar(90) NOT NULL,
            request_sha256 varchar(64) NOT NULL,
            manifest_sha256 varchar(64) NOT NULL,
            file_count integer NOT NULL CHECK (file_count > 0),
            size_bytes bigint NOT NULL CHECK (size_bytes >= 0),
            committed boolean NOT NULL DEFAULT false,
            pending_zip bytea,
            pending_source jsonb,
            pending_actor_id uuid CONSTRAINT fk_agent_hub_workspace_import_pending_actor
                REFERENCES agent_hub_users(id) ON DELETE RESTRICT,
            CHECK (committed = (pending_zip IS NULL)),
            CHECK (committed = (pending_source IS NULL)),
            CHECK (committed = (pending_actor_id IS NULL)),
            CHECK (pending_actor_id = actor_id),
            UNIQUE (tenant_id, actor_id, project_id, workspace_session_id, idempotency_key)
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX ix_agent_hub_workspace_import_pending_scope
        ON agent_hub_workspace_imports (tenant_id, project_id, workspace_session_id)
        WHERE NOT committed
    """)
    op.execute("""
        CREATE INDEX ix_agent_hub_workspace_import_pending_actor
        ON agent_hub_workspace_imports (pending_actor_id) WHERE pending_actor_id IS NOT NULL
    """)
    op.execute("""
        CREATE FUNCTION agent_hub_workspace_part(part text) RETURNS text
        LANGUAGE sql IMMUTABLE STRICT AS $$
            SELECT coalesce(nullif(trim(both '-_' from regexp_replace(
                regexp_replace(lower(part), '[^a-z0-9_-]+', '-', 'g'), '[-_]{2,}', '-', 'g'
            )), ''), 'default')
        $$
    """)
    op.execute("""
        CREATE FUNCTION agent_hub_guard_import_conversation() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'UPDATE' AND
               (NEW.tenant_id, NEW.conversation_id, NEW.project_id, NEW.workspace_path, NEW.archived_at)
               IS NOT DISTINCT FROM
               (OLD.tenant_id, OLD.conversation_id, OLD.project_id, OLD.workspace_path, OLD.archived_at)
            THEN
                RETURN NEW;
            END IF;
            IF EXISTS (
                SELECT FROM agent_hub_workspace_imports AS receipt
                WHERE receipt.tenant_id = OLD.tenant_id
                    AND receipt.project_id = OLD.project_id
                    AND receipt.workspace_session_id = OLD.workspace_path
                    AND receipt.conversation_id = OLD.conversation_id
                    AND NOT receipt.committed
            ) THEN
                RAISE EXCEPTION 'workspace source import is pending' USING ERRCODE = 'PZ001';
            END IF;
            IF TG_OP = 'DELETE' THEN
                RETURN OLD;
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER agent_hub_workspace_import_conversation_guard
        BEFORE DELETE OR UPDATE OF tenant_id, conversation_id, project_id, workspace_path, archived_at
        ON agent_hub_conversations FOR EACH ROW EXECUTE FUNCTION agent_hub_guard_import_conversation()
    """)
    op.execute("""
        CREATE FUNCTION agent_hub_workspace_lock_key(tenant uuid, project text, workspace text)
        RETURNS bigint LANGUAGE sql IMMUTABLE STRICT AS $$
            SELECT hashtextextended('workspace-import:' || tenant::text || ':'
                || project || ':' || workspace, 0)
        $$
    """)
    op.execute("""
        CREATE FUNCTION agent_hub_run_occupies_workspace(run agent_hub_runs)
        RETURNS boolean LANGUAGE sql IMMUTABLE STRICT AS $$
            SELECT (run).status NOT IN ('completed', 'failed', 'cancelled')
                OR (run).worker_id IS NOT NULL OR (run).worker_lease_token IS NOT NULL
                OR (run).worker_lease_expires_at IS NOT NULL OR (run).worker_heartbeat_at IS NOT NULL
        $$
    """)
    op.execute("""
        CREATE FUNCTION agent_hub_lock_run_workspace_admission() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            project text := agent_hub_workspace_part(NEW.routing_decision ->> 'project_id');
            workspace text := agent_hub_workspace_part(NEW.routing_decision ->> 'workspace_session_id');
        BEGIN
            IF project IS NULL OR workspace IS NULL OR NOT agent_hub_run_occupies_workspace(NEW) THEN
                RETURN NEW;
            END IF;
            IF TG_OP = 'UPDATE' THEN
                IF agent_hub_run_occupies_workspace(OLD) AND OLD.tenant_id = NEW.tenant_id
                    AND project = agent_hub_workspace_part(OLD.routing_decision ->> 'project_id')
                    AND workspace = agent_hub_workspace_part(OLD.routing_decision ->> 'workspace_session_id')
                THEN
                    RETURN NEW;
                END IF;
            END IF;
            PERFORM pg_advisory_xact_lock_shared(
                agent_hub_workspace_lock_key(NEW.tenant_id, project, workspace)
            );
            IF EXISTS (
                SELECT FROM agent_hub_workspace_imports AS receipt
                WHERE receipt.tenant_id = NEW.tenant_id
                    AND receipt.project_id = project
                    AND receipt.workspace_session_id = workspace
                    AND NOT receipt.committed
            ) THEN
                RAISE EXCEPTION 'workspace source import is pending' USING ERRCODE = 'PZ001';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER agent_hub_run_workspace_admission
        BEFORE INSERT OR UPDATE OF tenant_id, routing_decision, status, worker_id,
            worker_lease_token, worker_lease_expires_at, worker_heartbeat_at ON agent_hub_runs
        FOR EACH ROW EXECUTE FUNCTION agent_hub_lock_run_workspace_admission()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER agent_hub_run_workspace_admission ON agent_hub_runs")
    op.execute("DROP FUNCTION agent_hub_lock_run_workspace_admission()")
    op.execute("DROP FUNCTION agent_hub_run_occupies_workspace(agent_hub_runs)")
    op.execute("DROP FUNCTION agent_hub_workspace_lock_key(uuid, text, text)")
    op.execute("DROP FUNCTION agent_hub_workspace_part(text)")
    op.execute("DROP TRIGGER agent_hub_workspace_import_conversation_guard ON agent_hub_conversations")
    op.execute("DROP FUNCTION agent_hub_guard_import_conversation()")
    op.drop_table("agent_hub_workspace_imports")
