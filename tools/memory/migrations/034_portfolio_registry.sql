-- Durable portfolio registry backed by existing owner project identities.
-- All portfolio reads and writes authenticate through the designated Nexus project
-- (recognized by the immutable 'maven-home' tag; displayed with label 'Nexus').
-- Legacy project entities appear automatically and are adopted without changing UUIDs.
CREATE TABLE maven.portfolio_projects (
    project_id uuid PRIMARY KEY REFERENCES maven.memory_items(id) ON DELETE CASCADE,
    description text NOT NULL DEFAULT '' CHECK (length(description) <= 2000),
    state text NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'paused', 'archived')),
    version bigint NOT NULL DEFAULT 1 CHECK (version >= 1),
    last_from_revision text CHECK (last_from_revision IS NULL OR last_from_revision ~ '^[0-9a-f]{64}$'),
    last_op text CHECK (last_op IS NULL OR last_op IN ('create', 'lifecycle', 'attach', 'detach')),
    last_op_key text CHECK (last_op_key IS NULL OR length(last_op_key) <= 128),
    created_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT transaction_timestamp()
)
-- statement
CREATE TABLE maven.portfolio_workspace_paths (
    machine_id text NOT NULL CHECK (length(btrim(machine_id)) BETWEEN 1 AND 160),
    normalized_path text NOT NULL CHECK (length(btrim(normalized_path)) BETWEEN 2 AND 1024),
    project_id uuid NOT NULL REFERENCES maven.memory_items(id) ON DELETE CASCADE,
    first_attached_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    PRIMARY KEY (machine_id, normalized_path)
)
-- statement
CREATE TABLE maven.portfolio_workspaces (
    workspace_id uuid PRIMARY KEY,
    project_id uuid NOT NULL REFERENCES maven.memory_items(id) ON DELETE CASCADE,
    machine_id text NOT NULL CHECK (length(btrim(machine_id)) BETWEEN 1 AND 160),
    path text NOT NULL CHECK (length(btrim(path)) BETWEEN 2 AND 1024),
    normalized_path text NOT NULL CHECK (length(btrim(normalized_path)) BETWEEN 2 AND 1024),
    attached_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    detached_at timestamptz,
    last_sync timestamptz,
    last_reconcile timestamptz,
    status text CHECK (status IS NULL OR status ~ '^[a-z][a-z0-9_-]{0,63}$'),
    pending integer CHECK (pending IS NULL OR pending >= 0),
    reported_at timestamptz
)
-- statement
CREATE UNIQUE INDEX portfolio_workspaces_active_path
    ON maven.portfolio_workspaces(machine_id, normalized_path)
    WHERE detached_at IS NULL
-- statement
CREATE INDEX portfolio_workspaces_project_active
    ON maven.portfolio_workspaces(project_id, attached_at, workspace_id)
    WHERE detached_at IS NULL
-- statement
CREATE FUNCTION maven.portfolio_scrub(p uuid) RETURNS void
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
    DELETE FROM maven.portfolio_workspaces WHERE project_id = p;
    DELETE FROM maven.portfolio_workspace_paths WHERE project_id = p;
    DELETE FROM maven.portfolio_projects WHERE project_id = p;
END
$$
-- statement
CREATE FUNCTION maven.portfolio_erase_trigger() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
DECLARE p uuid;
BEGIN
    IF TG_TABLE_NAME = 'cleanup_receipts' THEN
        FOR p IN SELECT unnest(NEW.record_ids)
                 UNION SELECT c.record_id FROM maven.record_sources c
                 JOIN maven.records r ON r.id = c.record_id AND r.revision = c.revision
                 WHERE c.source_id = ANY(NEW.record_ids)
        LOOP
            PERFORM maven.portfolio_scrub(p);
        END LOOP;
    ELSIF NEW.kind IN ('project', 'record', 'source', 'lifecycle') THEN
        PERFORM maven.portfolio_scrub(NEW.id);
        IF NEW.kind IN ('source', 'record') THEN
            FOR p IN SELECT c.record_id FROM maven.record_sources c
                     JOIN maven.records r ON r.id = c.record_id AND r.revision = c.revision
                     WHERE c.source_id = NEW.id
            LOOP
                PERFORM maven.portfolio_scrub(p);
            END LOOP;
        END IF;
    END IF;
    RETURN NULL;
END
$$
-- statement
CREATE TRIGGER portfolio_reviewed_erase AFTER INSERT ON maven.redaction_work
    FOR EACH ROW EXECUTE FUNCTION maven.portfolio_erase_trigger()
-- statement
CREATE TRIGGER portfolio_restore_erase AFTER INSERT ON maven.narrow_absent_ids
    FOR EACH ROW EXECUTE FUNCTION maven.portfolio_erase_trigger()
-- statement
CREATE TRIGGER portfolio_legacy_erase AFTER INSERT ON maven.cleanup_receipts
    FOR EACH ROW WHEN (NEW.action = 'erase') EXECUTE FUNCTION maven.portfolio_erase_trigger()
-- statement
CREATE FUNCTION maven.portfolio_revision(
    project uuid,
    epoch uuid,
    record_rev integer,
    lifecycle_gen bigint,
    portfolio_ver bigint
) RETURNS text
LANGUAGE sql IMMUTABLE SET search_path = pg_catalog AS $$
    SELECT encode(sha256(convert_to(
        concat_ws(':', 'portfolio', project, epoch, record_rev, COALESCE(lifecycle_gen, 0), COALESCE(portfolio_ver, 0)),
        'UTF8')), 'hex')
$$
-- statement
CREATE FUNCTION maven.portfolio_project_json(p uuid, epoch uuid) RETURNS jsonb
LANGUAGE sql STABLE SET search_path = pg_catalog AS $$
    SELECT jsonb_build_object(
        'id', r.id,
        'label', CASE WHEN m.tags ? 'maven-home' THEN 'Nexus' ELSE left(m.data->>'name', 240) END,
        'description', COALESCE(pp.description, ''),
        'state', CASE
            WHEN COALESCE(l.archived, false) THEN 'archived'
            WHEN pp.state = 'paused' THEN 'paused'
            ELSE 'active'
        END,
        'revision', maven.portfolio_revision(r.id, epoch, r.revision, l.generation, pp.version),
        'is_nexus', (m.tags ? 'maven-home'),
        'workspaces', COALESCE((
            SELECT jsonb_agg(jsonb_build_object(
                'id', w.workspace_id,
                'machine_id', w.machine_id,
                'path', w.path,
                'attached_at', w.attached_at,
                'last_sync', w.last_sync,
                'last_reconcile', w.last_reconcile,
                'status', w.status,
                'pending', w.pending
            ) ORDER BY w.attached_at, w.workspace_id)
            FROM maven.portfolio_workspaces w
            WHERE w.project_id = r.id AND w.detached_at IS NULL
        ), '[]'::jsonb)
    )
    FROM maven.records r
    JOIN maven.memory_items m ON m.id = r.id
    LEFT JOIN maven.project_lifecycle l ON l.project_id = r.id
    LEFT JOIN maven.portfolio_projects pp ON pp.project_id = r.id
    WHERE r.id = p
      AND r.kind = 'entity'
      AND r.data_scope = 'owner'
      AND m.project_id IS NULL
      AND m.data->>'entity_type' = 'project'
      AND maven.memory_visible(r.id)
      AND NOT maven.redaction_marked('project', r.id)
$$
-- statement
CREATE FUNCTION maven.portfolio_run(req jsonb, env jsonb, actor text) RETURNS jsonb
LANGUAGE plpgsql VOLATILE SET search_path = pg_catalog AS $$
DECLARE
    op text := req->>'op';
    nexus_id uuid := (req->>'nexus_id')::uuid;
    p uuid := (req->>'project_id')::uuid;
    ws_id uuid := (req->>'workspace_id')::uuid;
    owner_instance uuid := (env->>'instance_id')::uuid;
    owner_epoch uuid := (env->>'recovery_epoch')::uuid;
    k uuid;
    nexus_rev integer;
    nexus_tags jsonb;
    page_limit integer := 50;
    out_result jsonb;
    existing_rec maven.records%ROWTYPE;
    existing_item maven.memory_items%ROWTYPE;
    pp maven.portfolio_projects%ROWTYPE;
    lifecycle_row maven.project_lifecycle%ROWTYPE;
    existing_ws maven.portfolio_workspaces%ROWTYPE;
    label text;
    desc_val text;
    payload jsonb;
    snapshot_doc jsonb;
    evidence uuid;
    target_state text;
    current_state text;
    current_rev text;
    action_hash text;
    m_id text;
    raw_path text;
    norm_p text;
    path_owner uuid;
BEGIN
    IF op NOT IN ('list', 'create', 'lifecycle', 'attach', 'detach', 'report') THEN
        RETURN jsonb_build_object('status', 'invalid_request');
    END IF;
    IF op <> 'list' AND (p IS NULL OR actor IS NULL OR length(btrim(actor)) = 0 OR length(actor) > 2048) THEN
        RETURN jsonb_build_object('status', 'invalid_request');
    END IF;
    -- Acquire project locks in canonical UUID order to prevent deadlocks with
    -- reconcile_request, handoff_run, memory_write, and lifecycle admin.
    FOR k IN SELECT DISTINCT v FROM unnest(ARRAY[nexus_id, p]) v WHERE v IS NOT NULL ORDER BY v LOOP
        IF op = 'list' OR (k = nexus_id AND p IS NOT NULL AND k <> p) THEN
            PERFORM pg_advisory_xact_lock_shared(hashtextextended('project-work:' || k::text, 0));
        ELSE
            PERFORM pg_advisory_xact_lock(hashtextextended('project-work:' || k::text, 0));
        END IF;
    END LOOP;

    -- Verify the designated Nexus project (immutable 'maven-home' tag, visible, non-archived).
    SELECT r.revision, m.tags INTO nexus_rev, nexus_tags
    FROM maven.records r JOIN maven.memory_items m ON m.id = r.id
    WHERE r.id = nexus_id
      AND r.kind = 'entity'
      AND r.data_scope = 'owner'
      AND m.project_id IS NULL
      AND m.data->>'entity_type' = 'project'
      AND maven.memory_visible(nexus_id)
      AND NOT maven.redaction_marked('project', nexus_id)
    FOR SHARE OF r, m;
    IF nexus_rev IS NULL THEN
        RETURN jsonb_build_object('status', 'project_unavailable');
    END IF;
    PERFORM s.id FROM maven.record_sources c JOIN maven.records s ON s.id = c.source_id
    WHERE c.record_id = nexus_id AND c.revision = nexus_rev FOR SHARE OF s;
    IF NOT maven.memory_visible(nexus_id) THEN
        RETURN jsonb_build_object('status', 'project_unavailable');
    END IF;
    IF maven.project_archived(nexus_id) THEN
        RETURN jsonb_build_object('status', 'project_archived');
    END IF;
    IF NOT (nexus_tags ? 'maven-home') THEN
        RETURN jsonb_build_object('status', 'not_authorized');
    END IF;

    IF op = 'list' THEN
        IF req ? 'limit' THEN
            IF jsonb_typeof(req->'limit') IS DISTINCT FROM 'number'
               OR (req->>'limit') !~ '^[1-9][0-9]*$'
               OR (req->>'limit')::bigint NOT BETWEEN 1 AND 200 THEN
                RETURN jsonb_build_object('status', 'invalid_request');
            END IF;
            page_limit := (req->>'limit')::integer;
        END IF;
        WITH visible_projects AS MATERIALIZED (
            SELECT r.id, maven.portfolio_project_json(r.id, owner_epoch) AS doc
            FROM maven.records r
            JOIN maven.memory_items m ON m.id = r.id
            WHERE r.kind = 'entity'
              AND r.data_scope = 'owner'
              AND m.project_id IS NULL
              AND m.data->>'entity_type' = 'project'
              AND maven.memory_visible(r.id)
              AND NOT maven.redaction_marked('project', r.id)
        ), stamp AS (
            SELECT encode(sha256(convert_to(
                jsonb_build_array(
                    owner_instance,
                    owner_epoch,
                    COALESCE((SELECT jsonb_agg(jsonb_build_array(id, doc->>'revision') ORDER BY id) FROM visible_projects), '[]'::jsonb)
                )::text, 'UTF8')), 'hex') AS token
        ), selected AS MATERIALIZED (
            SELECT id, doc, row_number() OVER (ORDER BY id) AS ord
            FROM visible_projects
            WHERE NOT req ? 'after_id' OR id > (req->>'after_id')::uuid
            ORDER BY id LIMIT page_limit + 1
        ), sized AS MATERIALIZED (
            SELECT id, doc, ord, sum(octet_length(doc::text) + 1) OVER (ORDER BY ord) AS bytes
            FROM selected WHERE ord <= page_limit
        ), page AS MATERIALIZED (
            SELECT id, doc FROM sized WHERE ord = 1 OR bytes <= 204800
        )
        SELECT CASE
            WHEN req ? 'expected_list_token' AND stamp.token <> req->>'expected_list_token'
                THEN jsonb_build_object('status', 'view_conflict')
            ELSE jsonb_build_object(
                'list_token', stamp.token,
                'projects', COALESCE((SELECT jsonb_agg(doc ORDER BY id) FROM page), '[]'::jsonb),
                'next_after_id', CASE
                    WHEN (SELECT count(*) FROM page) < (SELECT count(*) FROM selected)
                    THEN (SELECT id FROM page ORDER BY id DESC LIMIT 1)
                END
            )
        END INTO out_result FROM stamp;
        RETURN out_result;
    END IF;

    IF op = 'create' THEN
        label := req->>'label';
        desc_val := COALESCE(req->>'description', '');
        IF label IS NULL OR length(btrim(label)) = 0 OR length(label) > 240 OR length(desc_val) > 2000 THEN
            RETURN jsonb_build_object('status', 'invalid_request');
        END IF;
        IF maven.redaction_marked('project', p) OR maven.redaction_marked('record', p)
           OR EXISTS (SELECT 1 FROM maven.narrow_absent_ids WHERE kind = 'record' AND id = p) THEN
            RETURN jsonb_build_object('status', 'erased_record');
        END IF;
        SELECT * INTO existing_rec FROM maven.records WHERE id = p FOR UPDATE;
        IF FOUND THEN
            SELECT * INTO existing_item FROM maven.memory_items WHERE id = p FOR UPDATE;
            IF existing_item.id IS NULL OR existing_rec.kind <> 'entity' OR existing_rec.data_scope <> 'owner'
               OR existing_item.project_id IS NOT NULL OR existing_item.data->>'entity_type' <> 'project'
               OR NOT maven.memory_visible(p) THEN
                RETURN jsonb_build_object('status', 'idempotency_conflict');
            END IF;
            SELECT * INTO pp FROM maven.portfolio_projects WHERE project_id = p FOR UPDATE;
            IF (CASE WHEN existing_item.tags ? 'maven-home' THEN 'Nexus' ELSE existing_item.data->>'name' END) = label
               AND COALESCE(pp.description, '') = desc_val
               AND NOT maven.project_archived(p)
               AND COALESCE(pp.state, 'active') = 'active' THEN
                IF pp.project_id IS NULL THEN
                    INSERT INTO maven.portfolio_projects(project_id, description, state, version, last_op, last_op_key)
                    VALUES (p, desc_val, 'active', 1, 'create', p::text);
                END IF;
                RETURN jsonb_build_object('project', maven.portfolio_project_json(p, owner_epoch));
            END IF;
            RETURN jsonb_build_object('status', 'idempotency_conflict');
        END IF;
        IF lower(btrim(label)) = 'nexus' THEN
            RETURN jsonb_build_object('status', 'invalid_request');
        END IF;
        payload := jsonb_build_object('entity_type', 'project', 'name', label, 'aliases', '[]'::jsonb);
        evidence := maven.instruction_source(
            jsonb_build_object('origin', 'nexus-portfolio-registry',
                               'excerpt', 'Cloud project created through Nexus portfolio registry'),
            actor, 'Create portfolio project', 'owner');
        INSERT INTO maven.records(id, kind, revision, data_scope)
        VALUES (p, 'entity', 1, 'owner');
        INSERT INTO maven.memory_items(id, project_id, data, tags)
        VALUES (p, NULL, payload, '[]'::jsonb);
        snapshot_doc := jsonb_build_object('data', payload, 'tags', '[]'::jsonb, 'project_id', NULL);
        INSERT INTO maven.record_versions(record_id, revision, snapshot, content_hash, actor_id, change_reason)
        VALUES (p, 1, snapshot_doc,
                encode(sha256(convert_to(snapshot_doc::text, 'UTF8')), 'hex'),
                actor, 'Create portfolio project');
        INSERT INTO maven.record_sources(record_id, revision, source_id, source_revision)
        VALUES (p, 1, evidence, 1);
        INSERT INTO maven.portfolio_projects(project_id, description, state, version, last_op, last_op_key)
        VALUES (p, desc_val, 'active', 1, 'create', p::text);
        RETURN jsonb_build_object('project', maven.portfolio_project_json(p, owner_epoch));
    END IF;

    -- All remaining operations operate on an existing visible owner project entity.
    SELECT * INTO existing_rec FROM maven.records WHERE id = p FOR SHARE;
    SELECT * INTO existing_item FROM maven.memory_items WHERE id = p FOR SHARE;
    IF existing_rec.id IS NULL OR existing_item.id IS NULL
       OR existing_rec.kind <> 'entity' OR existing_rec.data_scope <> 'owner'
       OR existing_item.project_id IS NOT NULL OR existing_item.data->>'entity_type' <> 'project'
       OR NOT maven.memory_visible(p) OR maven.redaction_marked('project', p) THEN
        RETURN jsonb_build_object('status', 'project_unavailable');
    END IF;
    PERFORM s.id FROM maven.record_sources c JOIN maven.records s ON s.id = c.source_id
    WHERE c.record_id = p AND c.revision = existing_rec.revision FOR SHARE OF s;
    IF NOT maven.memory_visible(p) THEN
        RETURN jsonb_build_object('status', 'project_unavailable');
    END IF;
    SELECT * INTO lifecycle_row FROM maven.project_lifecycle WHERE project_id = p FOR UPDATE;
    SELECT * INTO pp FROM maven.portfolio_projects WHERE project_id = p FOR UPDATE;
    current_rev := maven.portfolio_revision(p, owner_epoch, existing_rec.revision, lifecycle_row.generation, pp.version);
    current_state := CASE
        WHEN COALESCE(lifecycle_row.archived, false) THEN 'archived'
        WHEN pp.state = 'paused' THEN 'paused'
        ELSE 'active'
    END;

    IF op = 'lifecycle' THEN
        target_state := req->>'state';
        IF target_state NOT IN ('active', 'paused', 'archived') OR req->>'revision' IS NULL THEN
            RETURN jsonb_build_object('status', 'invalid_request');
        END IF;
        IF (p = nexus_id OR existing_item.tags ? 'maven-home') AND target_state <> 'active' THEN
            RETURN jsonb_build_object('status', 'invalid_request');
        END IF;
        IF req->>'revision' <> current_rev THEN
            IF pp.project_id IS NOT NULL
               AND pp.last_from_revision = req->>'revision'
               AND pp.last_op = 'lifecycle'
               AND pp.last_op_key = target_state
               AND current_state = target_state THEN
                RETURN jsonb_build_object('project', maven.portfolio_project_json(p, owner_epoch));
            END IF;
            RETURN jsonb_build_object('status', 'revision_conflict');
        END IF;
        IF current_state = target_state THEN
            RETURN jsonb_build_object('project', maven.portfolio_project_json(p, owner_epoch));
        END IF;
        action_hash := encode(sha256(convert_to(
            concat_ws(':', 'portfolio-lifecycle', p, current_rev, target_state), 'UTF8')), 'hex');
        IF target_state = 'archived' THEN
            IF maven.redaction_marked('lifecycle', p) THEN
                RETURN jsonb_build_object('status', 'erased_record');
            END IF;
            INSERT INTO maven.project_lifecycle(project_id, archived, generation, action_key, actor_id, changed_at)
            VALUES (p, true, 1, action_hash, actor, transaction_timestamp())
            ON CONFLICT (project_id) DO UPDATE
            SET archived = true,
                generation = maven.project_lifecycle.generation + 1,
                action_key = EXCLUDED.action_key,
                actor_id = EXCLUDED.actor_id,
                changed_at = transaction_timestamp()
            WHERE NOT maven.project_lifecycle.archived;
        ELSIF COALESCE(lifecycle_row.archived, false) THEN
            IF maven.redaction_marked('lifecycle', p) THEN
                RETURN jsonb_build_object('status', 'erased_record');
            END IF;
            UPDATE maven.project_lifecycle
            SET archived = false,
                generation = generation + 1,
                action_key = action_hash,
                actor_id = actor,
                changed_at = transaction_timestamp()
            WHERE project_id = p AND archived;
        END IF;
        INSERT INTO maven.portfolio_projects(
            project_id, description, state, version, last_from_revision, last_op, last_op_key, updated_at)
        VALUES (p, '', target_state, 1, current_rev, 'lifecycle', target_state, transaction_timestamp())
        ON CONFLICT (project_id) DO UPDATE
        SET state = EXCLUDED.state,
            version = maven.portfolio_projects.version + 1,
            last_from_revision = EXCLUDED.last_from_revision,
            last_op = EXCLUDED.last_op,
            last_op_key = EXCLUDED.last_op_key,
            updated_at = transaction_timestamp();
        RETURN jsonb_build_object('project', maven.portfolio_project_json(p, owner_epoch));
    END IF;

    -- Archival blocks workspace binding and telemetry mutations until reactivated.
    IF current_state = 'archived' THEN
        RETURN jsonb_build_object('status', 'project_archived');
    END IF;

    IF ws_id IS NULL THEN
        RETURN jsonb_build_object('status', 'invalid_request');
    END IF;

    IF op = 'attach' THEN
        m_id := req->>'machine_id';
        raw_path := req->>'path';
        norm_p := COALESCE(req->>'normalized_path', raw_path);
        IF m_id IS NULL OR length(btrim(m_id)) = 0 OR length(m_id) > 160
           OR raw_path IS NULL OR length(raw_path) < 2 OR length(raw_path) > 1024
           OR norm_p IS NULL OR length(norm_p) < 2 OR length(norm_p) > 1024
           OR left(norm_p, 1) <> '/' THEN
            RETURN jsonb_build_object('status', 'invalid_request');
        END IF;
        PERFORM pg_advisory_xact_lock(hashtextextended('portfolio-path:' || m_id || ':' || norm_p, 0));
        SELECT * INTO existing_ws FROM maven.portfolio_workspaces WHERE workspace_id = ws_id FOR UPDATE;
        IF FOUND THEN
            IF existing_ws.project_id <> p
               OR existing_ws.machine_id <> m_id
               OR existing_ws.normalized_path <> norm_p THEN
                RETURN jsonb_build_object('status', 'idempotency_conflict');
            END IF;
            IF existing_ws.detached_at IS NULL THEN
                IF req ? 'revision' AND req->>'revision' <> current_rev
                   AND NOT (pp.project_id IS NOT NULL
                            AND pp.last_from_revision = req->>'revision'
                            AND pp.last_op = 'attach'
                            AND pp.last_op_key = ws_id::text) THEN
                    RETURN jsonb_build_object('status', 'revision_conflict');
                END IF;
                RETURN jsonb_build_object('project', maven.portfolio_project_json(p, owner_epoch));
            END IF;
            -- Reattaching an intentionally detached workspace requires the current project
            -- revision fence so automatic discovery/migration never reattaches it silently.
            IF NOT (req ? 'revision') OR req->>'revision' <> current_rev THEN
                RETURN jsonb_build_object('status', 'revision_conflict');
            END IF;
            SELECT project_id INTO path_owner
            FROM maven.portfolio_workspace_paths
            WHERE machine_id = m_id AND normalized_path = norm_p
            FOR UPDATE;
            IF FOUND AND path_owner <> p THEN
                RETURN jsonb_build_object('status', 'workspace_conflict');
            END IF;
            IF EXISTS (
                SELECT 1 FROM maven.portfolio_workspaces
                WHERE machine_id = m_id AND normalized_path = norm_p AND detached_at IS NULL
            ) THEN
                RETURN jsonb_build_object('status', 'workspace_conflict');
            END IF;
            IF path_owner IS NULL THEN
                INSERT INTO maven.portfolio_workspace_paths(machine_id, normalized_path, project_id)
                VALUES (m_id, norm_p, p);
            END IF;
            UPDATE maven.portfolio_workspaces
            SET detached_at = NULL,
                attached_at = transaction_timestamp(),
                path = raw_path,
                last_sync = NULL,
                last_reconcile = NULL,
                status = NULL,
                pending = NULL,
                reported_at = NULL
            WHERE workspace_id = ws_id AND project_id = p AND detached_at IS NOT NULL;
            INSERT INTO maven.portfolio_projects(
                project_id, description, state, version, last_from_revision, last_op, last_op_key, updated_at)
            VALUES (p, '', current_state, 1, current_rev, 'attach', ws_id::text, transaction_timestamp())
            ON CONFLICT (project_id) DO UPDATE
            SET version = maven.portfolio_projects.version + 1,
                last_from_revision = EXCLUDED.last_from_revision,
                last_op = 'attach',
                last_op_key = EXCLUDED.last_op_key,
                updated_at = transaction_timestamp();
            RETURN jsonb_build_object('project', maven.portfolio_project_json(p, owner_epoch));
        END IF;
        IF req ? 'revision' AND req->>'revision' <> current_rev THEN
            RETURN jsonb_build_object('status', 'revision_conflict');
        END IF;
        SELECT project_id INTO path_owner
        FROM maven.portfolio_workspace_paths
        WHERE machine_id = m_id AND normalized_path = norm_p
        FOR UPDATE;
        IF FOUND AND path_owner <> p THEN
            RETURN jsonb_build_object('status', 'workspace_conflict');
        END IF;
        IF NOT (req ? 'revision') AND EXISTS (
            SELECT 1 FROM maven.portfolio_workspaces
            WHERE project_id = p AND machine_id = m_id AND normalized_path = norm_p AND detached_at IS NOT NULL
        ) THEN
            RETURN jsonb_build_object('status', 'revision_conflict');
        END IF;
        IF EXISTS (
            SELECT 1 FROM maven.portfolio_workspaces
            WHERE machine_id = m_id AND normalized_path = norm_p AND detached_at IS NULL
        ) THEN
            RETURN jsonb_build_object('status', 'workspace_conflict');
        END IF;
        IF path_owner IS NULL THEN
            INSERT INTO maven.portfolio_workspace_paths(machine_id, normalized_path, project_id)
            VALUES (m_id, norm_p, p);
        END IF;
        INSERT INTO maven.portfolio_projects(
            project_id, description, state, version, last_from_revision, last_op, last_op_key, updated_at)
        VALUES (p, '', current_state, 1, CASE WHEN req ? 'revision' THEN current_rev ELSE NULL END,
                'attach', ws_id::text, transaction_timestamp())
        ON CONFLICT (project_id) DO UPDATE
        SET version = maven.portfolio_projects.version + 1,
            last_from_revision = EXCLUDED.last_from_revision,
            last_op = 'attach',
            last_op_key = EXCLUDED.last_op_key,
            updated_at = transaction_timestamp();
        INSERT INTO maven.portfolio_workspaces(workspace_id, project_id, machine_id, path, normalized_path)
        VALUES (ws_id, p, m_id, raw_path, norm_p);
        RETURN jsonb_build_object('project', maven.portfolio_project_json(p, owner_epoch));
    END IF;

    IF op = 'detach' THEN
        IF req->>'revision' IS NULL THEN
            RETURN jsonb_build_object('status', 'invalid_request');
        END IF;
        IF req->>'revision' <> current_rev THEN
            IF pp.project_id IS NOT NULL
               AND pp.last_from_revision = req->>'revision'
               AND pp.last_op = 'detach'
               AND pp.last_op_key = ws_id::text THEN
                RETURN jsonb_build_object('project', maven.portfolio_project_json(p, owner_epoch));
            END IF;
            RETURN jsonb_build_object('status', 'revision_conflict');
        END IF;
        UPDATE maven.portfolio_workspaces
        SET detached_at = transaction_timestamp()
        WHERE workspace_id = ws_id AND project_id = p AND detached_at IS NULL;
        IF NOT FOUND THEN
            RETURN jsonb_build_object('status', 'record_unavailable');
        END IF;
        UPDATE maven.portfolio_projects
        SET version = version + 1,
            last_from_revision = current_rev,
            last_op = 'detach',
            last_op_key = ws_id::text,
            updated_at = transaction_timestamp()
        WHERE project_id = p;
        RETURN jsonb_build_object('project', maven.portfolio_project_json(p, owner_epoch));
    END IF;

    -- op = 'report'
    UPDATE maven.portfolio_workspaces
    SET last_sync = COALESCE((req->>'last_sync')::timestamptz, last_sync),
        last_reconcile = COALESCE((req->>'last_reconcile')::timestamptz, last_reconcile),
        status = CASE WHEN req ? 'status' THEN req->>'status' ELSE status END,
        pending = CASE WHEN req ? 'pending' THEN (req->>'pending')::integer ELSE pending END,
        reported_at = transaction_timestamp()
    WHERE workspace_id = ws_id AND project_id = p AND detached_at IS NULL;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('status', 'record_unavailable');
    END IF;
    RETURN jsonb_build_object('project', maven.portfolio_project_json(p, owner_epoch));
END
$$
-- statement
CREATE FUNCTION maven.portfolio_request(req jsonb, actor text) RETURNS jsonb
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
    env jsonb := maven.lock_service_state();
    outcome jsonb;
    generation bigint;
BEGIN
    IF env->>'state' IS DISTINCT FROM 'ready'
       OR env->>'instance_id' IS DISTINCT FROM req->>'instance_id'
       OR env->>'recovery_epoch' IS DISTINCT FROM req->>'recovery_epoch' THEN
        outcome := jsonb_build_object('status', 'context_stale');
    ELSIF req->>'nexus_id' IS NULL OR req->>'op' IS NULL THEN
        outcome := jsonb_build_object('status', 'invalid_request');
    ELSE
        outcome := maven.portfolio_run(req, env, actor);
    END IF;
    SELECT COALESCE(i.generation, 0) INTO generation FROM maven.instruction_state i WHERE i.singleton;
    RETURN jsonb_build_object('result', outcome, 'service_state', env, 'authority_generation', COALESCE(generation, 0));
END
$$
-- statement
REVOKE ALL ON maven.portfolio_projects, maven.portfolio_workspace_paths, maven.portfolio_workspaces FROM PUBLIC
-- statement
REVOKE ALL ON FUNCTION maven.portfolio_scrub(uuid), maven.portfolio_erase_trigger(),
    maven.portfolio_revision(uuid,uuid,integer,bigint,bigint), maven.portfolio_project_json(uuid,uuid),
    maven.portfolio_run(jsonb,jsonb,text), maven.portfolio_request(jsonb,text) FROM PUBLIC
-- statement
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'maven_app') THEN
        EXECUTE 'GRANT EXECUTE ON FUNCTION maven.portfolio_request(jsonb,text) TO maven_app';
    END IF;
END
$$
