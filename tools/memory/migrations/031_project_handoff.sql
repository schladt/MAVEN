-- These are derived selectors and temporary staging, never an alternative writer
-- to reconcile_records. One trusted owner identity; project UUID is a selector.
CREATE TABLE maven.handoff_rules (
    project_id uuid PRIMARY KEY REFERENCES maven.memory_items(id) ON DELETE CASCADE,
    token text NOT NULL, version uuid NOT NULL DEFAULT gen_random_uuid(), derivation integer NOT NULL,
    rules jsonb NOT NULL CHECK (jsonb_typeof(rules)='array' AND jsonb_array_length(rules)<=256 AND octet_length(rules::text)<=65536),
    contributors uuid[] NOT NULL
)
-- statement
CREATE TABLE maven.handoff_queue (
    project_id uuid NOT NULL REFERENCES maven.memory_items(id) ON DELETE CASCADE, id uuid NOT NULL,
    instance_id uuid NOT NULL, epoch uuid NOT NULL, created_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    state text NOT NULL CHECK (state IN ('pending','claimed','delivered','rejected','cancelled','rerouted','erased')),
    digest text CHECK (digest ~ '^[0-9a-f]{64}$'), payload jsonb, dependencies uuid[] NOT NULL, destination uuid,
    PRIMARY KEY(project_id,id), CHECK ((state IN ('pending','claimed'))=(payload IS NOT NULL)),
    CHECK ((state='erased')=(digest IS NULL)), CHECK ((state='rerouted')=(destination IS NOT NULL)),
    CHECK (payload IS NULL OR (jsonb_typeof(payload->'actions')='array' AND jsonb_array_length(payload->'actions') BETWEEN 1 AND 16
           AND octet_length(payload::text)<=49152))
)
-- statement
CREATE INDEX handoff_pending ON maven.handoff_queue(project_id,id) WHERE state IN ('pending','claimed')
-- statement
-- Never keep a digest of erased material. Follow the actual single-item reroute
-- chain, not every independent delivery that happens to share a review UUID.
CREATE FUNCTION maven.handoff_scrub(p uuid, r uuid) RETURNS void LANGUAGE plpgsql SET search_path=pg_catalog AS $$
BEGIN
    DELETE FROM maven.handoff_rules WHERE project_id=p AND (r IS NULL OR r=ANY(contributors));
    WITH RECURSIVE affected(project_id,id,destination) AS (
        SELECT q.project_id,q.id,q.destination FROM maven.handoff_queue q
        WHERE q.project_id=p AND (r IS NULL OR r=ANY(q.dependencies)) AND q.state<>'erased'
        UNION SELECT q.project_id,q.id,q.destination FROM affected a JOIN maven.handoff_queue q ON (q.project_id,q.id)=(a.destination,a.id)
    ) UPDATE maven.handoff_queue q SET state='erased',digest=NULL,payload=NULL,destination=NULL,dependencies='{}'
      FROM affected a WHERE (q.project_id,q.id)=(a.project_id,a.id);
END $$
-- statement
-- Reviewed redaction uses redaction_work even on isolated replay when markers
-- already exist. Historical narrow erase can fence an ID absent in the backup.
-- Normal reconcile may also write a tombstone without a broad redaction job.
CREATE FUNCTION maven.handoff_erase_trigger() RETURNS trigger LANGUAGE plpgsql SET search_path=pg_catalog AS $$
DECLARE p uuid;
BEGIN
    IF TG_TABLE_NAME='reconcile_records' THEN PERFORM maven.handoff_scrub(NEW.project_id,NEW.id);
    ELSIF TG_TABLE_NAME='cleanup_receipts' THEN
        FOR p IN SELECT unnest(NEW.record_ids) UNION SELECT c.record_id FROM maven.record_sources c
                 JOIN maven.records r ON r.id=c.record_id AND r.revision=c.revision WHERE c.source_id=ANY(NEW.record_ids)
                 LOOP PERFORM maven.handoff_scrub(p,NULL); END LOOP;
    ELSIF NEW.kind IN ('project','record','source','lifecycle') THEN
        PERFORM maven.handoff_scrub(NEW.id,NULL);
        IF NEW.kind IN ('source','record') THEN
            FOR p IN SELECT c.record_id FROM maven.record_sources c JOIN maven.records r ON r.id=c.record_id
                     AND r.revision=c.revision WHERE c.source_id=NEW.id LOOP
                PERFORM maven.handoff_scrub(p,NULL); END LOOP;
        END IF;
    ELSIF NEW.kind='project_record' THEN
        IF TG_TABLE_NAME='redaction_work' THEN PERFORM maven.handoff_scrub(NEW.project_id,NEW.id);
        ELSE PERFORM maven.handoff_scrub(NEW.project,NEW.id); END IF;
    END IF;
    RETURN NULL;
END $$
-- statement
CREATE TRIGGER handoff_record_erased AFTER INSERT OR UPDATE ON maven.reconcile_records
    FOR EACH ROW WHEN (NEW.item->>'kind'='erased') EXECUTE FUNCTION maven.handoff_erase_trigger()
-- statement
CREATE TRIGGER handoff_reviewed_erase AFTER INSERT ON maven.redaction_work FOR EACH ROW EXECUTE FUNCTION maven.handoff_erase_trigger()
-- statement
CREATE TRIGGER handoff_restore_erase AFTER INSERT ON maven.narrow_absent_ids FOR EACH ROW EXECUTE FUNCTION maven.handoff_erase_trigger()
-- statement
CREATE TRIGGER handoff_legacy_erase AFTER INSERT ON maven.cleanup_receipts FOR EACH ROW WHEN (NEW.action='erase') EXECUTE FUNCTION maven.handoff_erase_trigger()
-- statement
CREATE VIEW maven.handoff_catalog AS SELECT m.id AS project_id, left(m.data->>'name',240) AS label,
    maven.reconcile_token(m.id,s.recovery_epoch,r.revision,l.generation,c.version) AS token
    FROM maven.memory_items m JOIN maven.records r ON r.id=m.id CROSS JOIN maven.service_state s
    LEFT JOIN maven.project_lifecycle l ON l.project_id=m.id LEFT JOIN maven.reconcile_projects c ON c.project_id=m.id
    WHERE s.singleton AND m.project_id IS NULL AND m.data->>'entity_type'='project' AND r.kind='entity' AND r.data_scope='owner'
    AND maven.memory_visible(m.id) AND NOT maven.project_archived(m.id) AND NOT maven.redaction_marked('project',m.id)
-- statement
CREATE FUNCTION maven.handoff_directory(req jsonb) RETURNS jsonb LANGUAGE sql STABLE SET search_path=pg_catalog AS $$
    WITH active AS MATERIALIZED (
        SELECT c.project_id,c.label,h.version FROM maven.handoff_catalog c LEFT JOIN maven.handoff_rules h
        ON h.project_id=c.project_id AND h.token=c.token AND h.derivation=1
    ), stamp AS (
        SELECT encode(sha256(convert_to(jsonb_build_array(req->'instance_id',req->'recovery_epoch',
            jsonb_agg(jsonb_build_array(project_id,label,version) ORDER BY project_id))::text,'UTF8')),'hex') AS token FROM active
    ), selected AS MATERIALIZED (
        SELECT * FROM active WHERE NOT req ? 'after_id' OR project_id>(req->>'after_id')::uuid ORDER BY project_id LIMIT 5
    ), page AS (SELECT * FROM selected ORDER BY project_id LIMIT 4)
    SELECT CASE WHEN req ? 'expected_directory_token' AND token<>req->>'expected_directory_token' THEN jsonb_build_object('status','view_conflict')
      ELSE jsonb_build_object('directory_token',token,'projects',COALESCE((SELECT jsonb_agg(jsonb_build_object('project_id',p.project_id,
        'label',p.label,'rules',h.rules) ORDER BY p.project_id) FROM page p LEFT JOIN maven.handoff_rules h
        ON h.project_id=p.project_id AND h.version=p.version),'[]'::jsonb),'next_after_id',CASE WHEN (SELECT count(*) FROM selected)>4
        THEN (SELECT project_id FROM page ORDER BY project_id DESC LIMIT 1) END) END FROM stamp
$$
-- statement
CREATE FUNCTION maven.handoff_receipt(q maven.handoff_queue) RETURNS jsonb LANGUAGE sql STABLE SET search_path=pg_catalog AS $$
    SELECT jsonb_build_object('id',q.id,'project_id',q.project_id,'state',q.state,'digest',q.digest,'created_at',q.created_at)
$$
-- statement
-- NULL means every prerequisite is still live/in-project; for ack, also prove
-- *current* record data matches each approved effect. History alone is not proof.
CREATE FUNCTION maven.handoff_check(p uuid, payload jsonb, proof boolean) RETURNS text LANGUAGE plpgsql STABLE SET search_path=pg_catalog AS $$
DECLARE a jsonb; rid uuid; rec jsonb; ref uuid; src jsonb; present_count integer; exact boolean; creates uuid[]; completed boolean;
BEGIN
    creates:=ARRAY(SELECT (v->>'id')::uuid FROM jsonb_array_elements(payload->'actions') v WHERE v->>'op'='create');
    FOR a IN SELECT value FROM jsonb_array_elements(payload->'actions') LOOP
        rid:=(a->>'id')::uuid;
        FOR ref IN SELECT rid UNION SELECT value::uuid FROM jsonb_array_elements_text(a#>'{data,related}') LOOP
            IF maven.redaction_marked('project_record',ref,p) OR EXISTS (SELECT FROM maven.narrow_absent_ids WHERE kind='project_record' AND project=p AND id=ref)
               OR EXISTS (SELECT FROM maven.reconcile_records WHERE project_id=p AND id=ref AND item->>'kind'='erased') THEN RETURN 'erased_record'; END IF;
            IF (proof OR NOT ref=ANY(creates)) AND NOT EXISTS (SELECT FROM maven.reconcile_records WHERE project_id=p AND id=ref) THEN
                RETURN 'dependency_unavailable'; END IF;
        END LOOP;
        SELECT wire::jsonb->'record' INTO rec FROM maven.reconcile_records WHERE project_id=p AND id=rid;
        IF a->>'op'='create' THEN
            IF rec IS NOT NULL AND (rec->'kind' IS DISTINCT FROM a->'kind' OR rec->'data' IS DISTINCT FROM a->'data') THEN RETURN 'dependency_conflict'; END IF;
        ELSIF a->>'op' IN ('append_sources','complete_task') THEN
            IF rec->>'kind' IS DISTINCT FROM 'task' OR (rec->'data' ? 'sources' AND jsonb_typeof(rec#>'{data,sources}') IS DISTINCT FROM 'array') THEN
                RETURN 'dependency_conflict'; END IF;
            completed:=a->>'op'='complete_task' AND rec#>>'{data,state}'='completed';
            IF a->>'op'='complete_task' THEN
                IF a ? 'results' AND (completed OR rec->'data' ? 'results')
                   AND rec#>'{data,results}' IS DISTINCT FROM a->'results' THEN RETURN 'dependency_conflict'; END IF;
                IF completed THEN
                    IF rec#>'{data,completed_on}' IS DISTINCT FROM a->'completed_on' THEN RETURN 'dependency_conflict'; END IF;
                ELSIF proof OR rec#>'{data,state}' IS DISTINCT FROM a->'expected_state' OR (rec->'data' ? 'completed_on'
                       AND rec#>'{data,completed_on}' IS DISTINCT FROM a->'completed_on') THEN RETURN 'dependency_conflict'; END IF;
            END IF;
            FOR src IN SELECT value FROM jsonb_array_elements(a->'sources') LOOP
                SELECT count(*),bool_and(s=src) INTO present_count,exact FROM jsonb_array_elements(rec#>'{data,sources}') s
                WHERE s->'source'=src->'source' AND s->'id'=src->'id';
                IF present_count>1 OR exact IS FALSE OR ((proof OR completed) AND present_count<>1) THEN RETURN 'dependency_conflict'; END IF;
            END LOOP;
        ELSE RETURN 'invalid_request'; END IF;
    END LOOP;
    RETURN NULL;
END $$
-- statement
CREATE FUNCTION maven.handoff_run(req jsonb, env jsonb) RETURNS jsonb LANGUAGE plpgsql VOLATILE SET search_path=pg_catalog AS $$
DECLARE p uuid:=(req->>'project_id')::uuid; dest uuid:=(req->>'destination_project_id')::uuid; k uuid;
    h uuid:=(req->>'id')::uuid; op text:=req->>'op'; token text; guard jsonb; ruleset jsonb:=req->'rules'; deps uuid[];
    q maven.handoff_queue%ROWTYPE; dest_row maven.handoff_queue%ROWTYPE; problem text; document jsonb; checksum text;
    owner_instance uuid:=(env->>'instance_id')::uuid; owner_epoch uuid:=(env->>'recovery_epoch')::uuid;
BEGIN
    -- Lock both routes in the same order, including when one does not yet have
    -- a queue row. Archive/restore, normal apply and delivery use these locks.
    FOR k IN SELECT DISTINCT v FROM unnest(ARRAY[p,dest]) v WHERE v IS NOT NULL ORDER BY v LOOP
        IF op IN ('pending','directory','status') THEN PERFORM pg_advisory_xact_lock_shared(hashtextextended('project-work:'||k::text,0));
        ELSE PERFORM pg_advisory_xact_lock(hashtextextended('project-work:'||k::text,0)); END IF;
        -- Share-lock identity and its current citations through commit, as in 025.
        PERFORM r.id FROM maven.records r JOIN maven.memory_items m ON m.id=r.id WHERE r.id=k FOR SHARE OF r,m;
        PERFORM s.id FROM maven.record_sources c JOIN maven.records r ON r.id=c.record_id AND r.revision=c.revision
            JOIN maven.records s ON s.id=c.source_id WHERE r.id=k FOR SHARE OF s;
        SELECT c.token INTO token FROM maven.handoff_catalog c WHERE c.project_id=k;
        IF token IS NULL THEN RETURN jsonb_build_object('status',CASE WHEN maven.memory_visible(k) AND maven.project_archived(k)
            THEN 'project_archived' ELSE 'project_unavailable' END); END IF;
    END LOOP;
    IF op='directory' THEN RETURN maven.handoff_directory(req); END IF;
    IF op='publish' THEN
        IF token IS DISTINCT FROM req->>'expected_token' THEN RETURN jsonb_build_object('status','view_conflict'); END IF;
        deps:=ARRAY(SELECT DISTINCT (v->>'record_id')::uuid FROM jsonb_array_elements(ruleset) v);
        IF EXISTS (SELECT FROM unnest(deps) ref WHERE NOT EXISTS (SELECT FROM maven.reconcile_records r
            WHERE r.project_id=p AND r.id=ref AND r.item->>'kind'<>'erased')) THEN RETURN jsonb_build_object('status','view_conflict'); END IF;
        INSERT INTO maven.handoff_rules(project_id,token,derivation,rules,contributors) VALUES(p,token,1,ruleset,deps)
        ON CONFLICT(project_id) DO UPDATE SET token=excluded.token,version=gen_random_uuid(),derivation=1,rules=excluded.rules,contributors=excluded.contributors
        WHERE (handoff_rules.token,handoff_rules.derivation,handoff_rules.rules) IS DISTINCT FROM (excluded.token,1,excluded.rules);
        RETURN jsonb_build_object('token',token);
    END IF;
    IF op='pending' THEN
        WITH selected AS MATERIALIZED (SELECT * FROM maven.handoff_queue WHERE project_id=p AND instance_id=owner_instance AND epoch=owner_epoch
            AND state IN ('pending','claimed') AND (NOT req ? 'after_id' OR id>(req->>'after_id')::uuid) ORDER BY id LIMIT 5),
        page AS (SELECT * FROM selected ORDER BY id LIMIT 4)
        SELECT jsonb_build_object('items',COALESCE(jsonb_agg(maven.handoff_receipt(page::maven.handoff_queue)||jsonb_build_object('payload',page.payload) ORDER BY page.id),'[]'::jsonb),
            'next_after_id',CASE WHEN (SELECT count(*) FROM selected)>4 THEN (SELECT id FROM page ORDER BY id DESC LIMIT 1) END) INTO guard FROM page;
        RETURN guard || jsonb_build_object('routing_token',CASE WHEN token=(SELECT h.token FROM maven.handoff_rules h
            WHERE h.project_id=p AND h.derivation=1) THEN token END);
    END IF;
    SELECT * INTO q FROM maven.handoff_queue WHERE project_id=p AND id=h;
    IF FOUND AND (q.instance_id,q.epoch)<>(owner_instance,owner_epoch) THEN RETURN jsonb_build_object('status','context_stale'); END IF;
    IF q.state='erased' AND op<>'status' THEN RETURN jsonb_build_object('status','erased_record'); END IF;
    IF op='enqueue' THEN
        document:=(req->>'wire')::jsonb; checksum:=encode(sha256(convert_to(req->>'wire','UTF8')),'hex');
        IF q.id IS NOT NULL THEN
            IF q.digest IS DISTINCT FROM checksum THEN RETURN jsonb_build_object('status','idempotency_conflict'); END IF;
            RETURN maven.handoff_receipt(q);
        END IF;
    ELSE
        IF q.id IS NULL THEN RETURN jsonb_build_object('status','record_unavailable'); END IF;
        IF op='status' THEN RETURN maven.handoff_receipt(q); END IF;
        IF q.digest IS DISTINCT FROM req->>'digest' THEN RETURN jsonb_build_object('status','idempotency_conflict'); END IF;
        IF op IN ('reroute','prepare_reroute') AND q.state='rerouted' AND q.destination=dest THEN
            SELECT * INTO dest_row FROM maven.handoff_queue WHERE project_id=dest AND id=h;
            IF dest_row.id IS NULL OR dest_row.state='erased' THEN RETURN jsonb_build_object('status','erased_record'); END IF;
            RETURN maven.handoff_receipt(dest_row);
        END IF;
        IF (op='ack' AND q.state='delivered') OR (op='reject' AND q.state='rejected') OR (op='cancel' AND q.state='cancelled') THEN
            RETURN maven.handoff_receipt(q); END IF;
        IF q.state NOT IN ('pending','claimed') OR (q.state='claimed' AND op NOT IN ('ack','claim')) THEN RETURN jsonb_build_object('status','claim_conflict'); END IF;
        IF op='ack' OR op='claim' THEN
            IF op='ack' AND token IS DISTINCT FROM req->>'expected_token' THEN RETURN jsonb_build_object('status','view_conflict'); END IF;
            problem:=maven.handoff_check(p,q.payload,op='ack');
            IF problem IS NOT NULL THEN RETURN jsonb_build_object('status',problem); END IF;
            IF op='claim' AND q.state='claimed' THEN RETURN maven.handoff_receipt(q); END IF;
        END IF;
        IF op='prepare_reroute' THEN RETURN jsonb_build_object('payload',q.payload); END IF;
        IF op='reroute' THEN
            IF EXISTS (SELECT FROM maven.handoff_queue WHERE project_id=dest AND id=h) THEN RETURN jsonb_build_object('status','idempotency_conflict'); END IF;
            document:=(req->>'wire')::jsonb; checksum:=encode(sha256(convert_to(req->>'wire','UTF8')),'hex');
        ELSIF op IN ('ack','claim','reject','cancel') THEN
            UPDATE maven.handoff_queue SET state=CASE op WHEN 'ack' THEN 'delivered' WHEN 'claim' THEN 'claimed' WHEN 'cancel' THEN 'cancelled' ELSE 'rejected' END,
                payload=CASE WHEN op='claim' THEN payload END WHERE project_id=p AND id=h RETURNING * INTO q;
            RETURN maven.handoff_receipt(q);
        ELSE RETURN jsonb_build_object('status','invalid_request'); END IF;
    END IF;
    k:=COALESCE(dest,p);
    IF document IS NULL OR jsonb_typeof(document->'actions') IS DISTINCT FROM 'array' OR jsonb_array_length(document->'actions') NOT BETWEEN 1 AND 16 THEN
        RETURN jsonb_build_object('status','invalid_request'); END IF;
    problem:=maven.handoff_check(k,document,false);
    IF problem IS NOT NULL THEN RETURN jsonb_build_object('status',problem); END IF;
    deps:=ARRAY(SELECT (v->>'id')::uuid FROM jsonb_array_elements(document->'actions') v UNION
        SELECT ref::uuid FROM jsonb_array_elements(document->'actions') v CROSS JOIN LATERAL jsonb_array_elements_text(v#>'{data,related}') ref);
    INSERT INTO maven.handoff_queue(project_id,id,instance_id,epoch,state,digest,payload,dependencies)
        VALUES(k,h,owner_instance,owner_epoch,'pending',checksum,document,deps) RETURNING * INTO dest_row;
    IF op='reroute' THEN UPDATE maven.handoff_queue SET state='rerouted',payload=NULL,destination=dest WHERE project_id=p AND id=h; END IF;
    RETURN maven.handoff_receipt(dest_row);
END $$
-- statement
CREATE FUNCTION maven.handoff_request(req jsonb) RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE env jsonb:=maven.lock_service_state(); outcome jsonb;
BEGIN
    IF env->>'state' IS DISTINCT FROM 'ready' OR env->>'instance_id' IS DISTINCT FROM req->>'instance_id'
       OR env->>'recovery_epoch' IS DISTINCT FROM req->>'recovery_epoch' THEN outcome:=jsonb_build_object('status','context_stale');
    ELSIF req->>'project_id' IS NULL OR req->>'op' IS NULL OR
       (req ? 'destination_project_id') <> (req->>'op' IN ('prepare_reroute','reroute')) OR
       (req ? 'destination_project_id' AND (req->>'destination_project_id' IS NULL OR req->>'project_id'=req->>'destination_project_id')) THEN
       outcome:=jsonb_build_object('status','invalid_request');
    ELSE outcome:=maven.handoff_run(req,env); END IF;
    RETURN jsonb_build_object('result',outcome,'service_state',env,'authority_generation',0);
END $$
-- statement
REVOKE ALL ON maven.handoff_rules,maven.handoff_queue,maven.handoff_catalog FROM PUBLIC
-- statement
REVOKE ALL ON FUNCTION maven.handoff_scrub(uuid,uuid),maven.handoff_erase_trigger(),maven.handoff_directory(jsonb),
    maven.handoff_receipt(maven.handoff_queue),maven.handoff_check(uuid,jsonb,boolean),maven.handoff_run(jsonb,jsonb),maven.handoff_request(jsonb) FROM PUBLIC
