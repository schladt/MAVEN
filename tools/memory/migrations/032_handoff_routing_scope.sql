-- A publication has two pins: its exact reconcile token, and the same project
-- identity/epoch/lifecycle independent of ordinary record-set version changes.
ALTER TABLE maven.handoff_rules ADD COLUMN scope_token text
-- statement
CREATE OR REPLACE VIEW maven.handoff_catalog AS SELECT m.id AS project_id, left(m.data->>'name',240) AS label,
    maven.reconcile_token(m.id,s.recovery_epoch,r.revision,l.generation,c.version) AS token,
    maven.reconcile_token(m.id,s.recovery_epoch,r.revision,l.generation,NULL) AS scope_token
    FROM maven.memory_items m JOIN maven.records r ON r.id=m.id CROSS JOIN maven.service_state s
    LEFT JOIN maven.project_lifecycle l ON l.project_id=m.id LEFT JOIN maven.reconcile_projects c ON c.project_id=m.id
    WHERE s.singleton AND m.project_id IS NULL AND m.data->>'entity_type'='project' AND r.kind='entity' AND r.data_scope='owner'
    AND maven.memory_visible(m.id) AND NOT maven.project_archived(m.id) AND NOT maven.redaction_marked('project',m.id)
-- statement
-- An old, already mismatched token cannot prove its publication scope, even
-- if it might have been published when the project had no records.
UPDATE maven.handoff_rules h SET scope_token=c.scope_token FROM maven.handoff_catalog c
    WHERE c.project_id=h.project_id AND c.token=h.token AND h.derivation=1
-- statement
CREATE FUNCTION maven.handoff_pin_scope() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog AS $$
BEGIN
    SELECT c.scope_token INTO NEW.scope_token FROM maven.handoff_catalog c WHERE c.project_id=NEW.project_id AND c.token=NEW.token;
    RETURN NEW;
END $$
-- statement
CREATE TRIGGER handoff_pin_scope BEFORE INSERT OR UPDATE OF token ON maven.handoff_rules
    FOR EACH ROW EXECUTE FUNCTION maven.handoff_pin_scope()
-- statement
REVOKE ALL ON FUNCTION maven.handoff_pin_scope() FROM PUBLIC
-- statement
CREATE OR REPLACE FUNCTION maven.handoff_directory(req jsonb) RETURNS jsonb LANGUAGE sql STABLE SET search_path=pg_catalog AS $$
    WITH mode AS (SELECT req @> '{"include_stale":true}'::jsonb AS extended), active AS MATERIALIZED (
        SELECT c.project_id,c.label,h.version,CASE WHEN h.version IS NULL THEN 'unavailable'
            WHEN h.token=c.token THEN 'current' ELSE 'stale' END AS rules_status
        FROM mode CROSS JOIN maven.handoff_catalog c LEFT JOIN maven.handoff_rules h ON h.project_id=c.project_id
            AND h.derivation=1 AND (h.token=c.token OR (mode.extended AND h.scope_token=c.scope_token))
    ), stamp AS (
        SELECT encode(sha256(convert_to(jsonb_build_array(req->'instance_id',req->'recovery_epoch',
            jsonb_agg(CASE WHEN mode.extended THEN jsonb_build_array(project_id,label,version,rules_status)
                ELSE jsonb_build_array(project_id,label,version) END ORDER BY project_id))::text,'UTF8')),'hex') AS token FROM active,mode
    ), selected AS MATERIALIZED (
        SELECT * FROM active WHERE NOT req ? 'after_id' OR project_id>(req->>'after_id')::uuid ORDER BY project_id LIMIT 5
    ), page AS (SELECT * FROM selected ORDER BY project_id LIMIT 4)
    SELECT CASE WHEN req ? 'expected_directory_token' AND token<>req->>'expected_directory_token' THEN jsonb_build_object('status','view_conflict')
      ELSE jsonb_build_object('directory_token',token,'projects',COALESCE((SELECT jsonb_agg(jsonb_build_object('project_id',p.project_id,
        'label',p.label,'rules',h.rules) || CASE WHEN mode.extended THEN jsonb_build_object('rules_status',p.rules_status)
        ELSE '{}'::jsonb END ORDER BY p.project_id) FROM page p LEFT JOIN maven.handoff_rules h
        ON h.project_id=p.project_id AND h.version=p.version),'[]'::jsonb),'next_after_id',CASE WHEN (SELECT count(*) FROM selected)>4
        THEN (SELECT project_id FROM page ORDER BY project_id DESC LIMIT 1) END) END FROM stamp,mode
$$
