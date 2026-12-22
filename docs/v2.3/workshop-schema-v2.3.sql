-- Robotic Workshop PostgreSQL V2.3, PostgreSQL 15+. Reference DDL for new schema.
-- In deployment use versioned Alembic; do NOT run against an existing projects schema.
BEGIN;
CREATE SCHEMA workshop;
SET LOCAL search_path=workshop,pg_catalog;

-- Object keys are private ASCII paths; all authoritative bytes still validated by application.
CREATE FUNCTION workshop.safe_key(k text) RETURNS boolean LANGUAGE sql IMMUTABLE STRICT
AS $$ SELECT length(k) BETWEEN 1 AND 1024 AND k ~ '^[A-Za-z0-9_./-]+$'
 AND k !~ '(^|/)\.\.?(/|$)' AND k !~ '(^/|/$|//)' $$;

CREATE FUNCTION workshop.valid_view_keys(v jsonb, m text) RETURNS boolean
LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE r text; k text; seen text[]:=ARRAY[m];
BEGIN
 IF NOT coalesce(jsonb_typeof(v)='object' AND workshop.safe_key(m),false) THEN RETURN false; END IF;
 IF (SELECT count(*) FROM jsonb_object_keys(v))<>6 THEN RETURN false; END IF;
 FOREACH r IN ARRAY ARRAY['front','back','left','right','top','bottom'] LOOP
   k:=v->>r;
   IF NOT coalesce(jsonb_typeof(v->r)='string' AND workshop.safe_key(k) AND k<>ALL(seen),false) THEN RETURN false; END IF;
   seen:=array_append(seen,k);
 END LOOP;
 RETURN true;
END $$;

-- Manifest representation is map of seven roles; role model for model/archive/assembly JSON.
-- ETag is opaque conditional-write validator, never a cryptographic hash.
CREATE FUNCTION workshop.valid_manifest(v jsonb, m text, views jsonb, fmt text)
RETURNS boolean LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE r text; d jsonb; n numeric; allowed text; expected_key text;
BEGIN
 IF NOT coalesce(jsonb_typeof(v)='object' AND workshop.valid_view_keys(views,m),false) THEN RETURN false; END IF;
 IF (SELECT count(*) FROM jsonb_object_keys(v))<>7 THEN RETURN false; END IF;
 FOREACH r IN ARRAY ARRAY['model','front','back','left','right','top','bottom'] LOOP
   d:=v->r;
   expected_key:=CASE WHEN r='model' THEN m ELSE views->>r END;
   allowed:=CASE WHEN r<>'model' THEN 'image/png'
     WHEN fmt='glb' THEN 'model/gltf-binary'
     WHEN fmt='urdf' THEN 'application/xml'
     WHEN fmt='zip' THEN 'application/zip'
     WHEN fmt='7z' THEN 'application/x-7z-compressed'
     WHEN fmt='assembly_json' THEN 'application/json' ELSE NULL END;
   IF NOT coalesce(jsonb_typeof(d)='object' AND d->>'key'=expected_key
      AND jsonb_typeof(d->'bytes')='number'
      AND jsonb_typeof(d->'sha256')='string' AND d->>'sha256' ~ '^[a-f0-9]{64}$'
      AND jsonb_typeof(d->'contentType')='string' AND d->>'contentType'=allowed
      AND jsonb_typeof(d->'etag')='string' AND length(d->>'etag') BETWEEN 1 AND 256,false) THEN RETURN false; END IF;
   n:=(d->>'bytes')::numeric;
   IF n<>trunc(n) OR n<=0 OR n>(CASE WHEN r='model' THEN 33554432 ELSE 8388608 END) THEN RETURN false; END IF;
 END LOOP;
 RETURN true;
END $$;

CREATE FUNCTION workshop.valid_scale(v jsonb) RETURNS boolean LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE n jsonb;
BEGIN
 IF jsonb_typeof(v) IS DISTINCT FROM 'array' THEN RETURN false; END IF;
 IF jsonb_array_length(v)<>3 THEN RETURN false; END IF;
 FOR n IN SELECT value FROM jsonb_array_elements(v) LOOP
   IF jsonb_typeof(n)<>'number' OR (n#>>'{}')::numeric<=0 OR (n#>>'{}')::numeric>1000000 THEN RETURN false; END IF;
 END LOOP;
 RETURN true;
END $$;

-- Additional URDF components, derived files and owned assembly dependencies.
-- Arrays are bounded; required fields validated and no collisions with primary role keys.
CREATE FUNCTION workshop.valid_extra_files(v jsonb, deps jsonb, m text, views jsonb)
RETURNS boolean LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE d jsonb; k text; n numeric; total numeric:=0; seen text[]:=ARRAY[m];
BEGIN
 IF jsonb_typeof(v) IS DISTINCT FROM 'array' OR jsonb_typeof(deps) IS DISTINCT FROM 'array'
    OR NOT workshop.valid_view_keys(views,m) THEN RETURN false; END IF;
 IF jsonb_array_length(v)+jsonb_array_length(deps)>1024 THEN RETURN false; END IF;
 SELECT seen||array_agg(value) INTO seen FROM jsonb_each_text(views);
 FOR d IN SELECT value FROM jsonb_array_elements(v||deps) LOOP
   k:=d->>'key';
   IF NOT coalesce(jsonb_typeof(d)='object'
      AND jsonb_typeof(d->'key')='string' AND workshop.safe_key(k) AND k<>ALL(seen)
      AND jsonb_typeof(d->'bytes')='number'
      AND jsonb_typeof(d->'sha256')='string' AND d->>'sha256' ~ '^[a-f0-9]{64}$'
      AND jsonb_typeof(d->'contentType')='string' AND d->>'contentType' ~ '^[a-z0-9.+_-]+/[a-z0-9.+_-]+$'
      AND jsonb_typeof(d->'etag')='string' AND length(d->>'etag') BETWEEN 1 AND 256,false)
   THEN RETURN false; END IF;
   n:=(d->>'bytes')::numeric;
   IF n<>trunc(n) OR n<=0 OR n>33554432 THEN RETURN false; END IF;
   total:=total+n;
   IF total>1073741824 THEN RETURN false; END IF;
   seen:=array_append(seen,k);
 END LOOP;
 RETURN true;
END $$;

-- Initial non-AI upload paths are durable per-row reservations, not history versions.
-- Append-only retired prefixes are exact and never reused; bound the queue to 16.
CREATE FUNCTION workshop.valid_retired_creations(v jsonb, asset_id uuid, current_fence bigint, active_prefix text)
RETURNS boolean LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE d jsonb; p text; seen text[]:=ARRAY[]::text[]; ts text; tail text;
BEGIN
 IF jsonb_typeof(v) IS DISTINCT FROM 'array' THEN RETURN false; END IF;
 IF jsonb_array_length(v)>16 THEN RETURN false; END IF;
 FOR d IN SELECT value FROM jsonb_array_elements(v) LOOP
   p:=d->>'prefix'; ts:=d->>'retiredAt';
   IF NOT coalesce(jsonb_typeof(d)='object' AND jsonb_typeof(d->'prefix')='string'
       AND jsonb_typeof(d->'retiredAt')='string' AND workshop.safe_key(p)
       AND p ~ ('/'||asset_id::text||'/create/[1-9][0-9]{0,18}$')
       AND ts ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?(Z|\+00:00)$'
       AND p<>ALL(seen) AND (active_prefix IS NULL OR p<>active_prefix),false) THEN RETURN false; END IF;
   IF (SELECT count(*) FROM jsonb_object_keys(d))<>2 THEN RETURN false; END IF;
   tail:=regexp_replace(p,'^.*/','');
   IF tail::numeric>current_fence THEN RETURN false; END IF;
   seen:=array_append(seen,p);
 END LOOP;
 RETURN true;
END $$;

CREATE FUNCTION workshop.valid_creation_path(p text, asset_id uuid, fence bigint, m text, views jsonb)
RETURNS boolean LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE base text; k text;
BEGIN
 IF NOT coalesce(workshop.safe_key(p) AND fence>0 AND
    right(p,length('/'||asset_id::text||'/create/'||fence::text))=
    '/'||asset_id::text||'/create/'||fence::text AND workshop.valid_view_keys(views,m),false)
 THEN RETURN false; END IF;
 base:=p||'/';
 IF left(m,length(base))<>base THEN RETURN false; END IF;
 FOR k IN SELECT value FROM jsonb_each_text(views) LOOP
   IF left(k,length(base))<>base THEN RETURN false; END IF;
 END LOOP;
 RETURN true;
END $$;

CREATE TABLE team_workspaces (
 id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
 official_team_id text NOT NULL UNIQUE CHECK(official_team_id ~ '^[A-Za-z0-9_-]{1,128}$' AND lower(official_team_id)<>'robot_library'),
 team_name text NOT NULL CHECK(length(btrim(team_name)) BETWEEN 1 AND 256),
 member_nt text[] NOT NULL DEFAULT '{}' CHECK(array_position(member_nt,NULL) IS NULL),
 roster_revision bigint NOT NULL CHECK(roster_revision>=0),
 is_active boolean NOT NULL DEFAULT true,
 roster_updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 CHECK(length(official_team_id)>0)
);
CREATE INDEX team_members_idx ON team_workspaces USING gin(member_nt);

CREATE TABLE workspace_role_grants (
 id uuid PRIMARY KEY DEFAULT gen_random_uuid(), nt text NOT NULL CHECK(length(btrim(nt)) BETWEEN 1 AND 128),
 role text NOT NULL DEFAULT 'admin' CHECK(role='admin'),
 granted_by text NOT NULL, granted_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 revoked_by text, revoked_at timestamptz,
 CHECK((revoked_at IS NULL)=(revoked_by IS NULL)),
 CHECK(revoked_at IS NULL OR revoked_at>=granted_at)
);
CREATE UNIQUE INDEX active_role ON workspace_role_grants(nt,role) WHERE revoked_at IS NULL;

CREATE TABLE job_runtime_config (
 scope text PRIMARY KEY CHECK(scope IN ('global','image_video','text')),
 max_active integer NOT NULL CHECK(max_active BETWEEN 0 AND 10000),
 max_starts integer NOT NULL CHECK(max_starts BETWEEN 0 AND 100000),
 window_seconds integer NOT NULL CHECK(window_seconds BETWEEN 1 AND 86400),
 -- global applies combined processes' new AI admission cap; per-process cap not multiplied per-source.
 worker_max_active integer NOT NULL CHECK(worker_max_active BETWEEN 0 AND 1000),
 lease_seconds int NOT NULL DEFAULT 240 CHECK(lease_seconds BETWEEN 30 AND 3600),
 heartbeat_seconds int NOT NULL DEFAULT 30 CHECK(heartbeat_seconds BETWEEN 1 AND 300),
 poll_seconds int NOT NULL DEFAULT 30 CHECK(poll_seconds BETWEEN 1 AND 300),
 CHECK(2*heartbeat_seconds<lease_seconds),
 last_request_id uuid, last_request_fingerprint text,
 last_request_result jsonb CHECK(last_request_result IS NULL OR jsonb_typeof(last_request_result)='object' AND octet_length(last_request_result::text)<=8192),
 CHECK((last_request_id IS NULL)=(last_request_fingerprint IS NULL) AND (last_request_id IS NULL)=(last_request_result IS NULL)),
 CHECK(last_request_fingerprint IS NULL OR last_request_fingerprint ~ '^[a-f0-9]{64}$'),
 revision bigint NOT NULL DEFAULT 0 CHECK(revision>=0),
 updated_by text NOT NULL, updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
INSERT INTO job_runtime_config(scope,max_active,max_starts,window_seconds,worker_max_active,updated_by)
VALUES ('global',4,2,60,2,'bootstrap'),('image_video',2,2,60,2,'bootstrap'),('text',2,2,60,2,'bootstrap');

CREATE TABLE generation_jobs (
 id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
 workspace_id uuid NOT NULL REFERENCES team_workspaces,
 created_by text NOT NULL CHECK(length(btrim(created_by)) BETWEEN 1 AND 128),
 request_id uuid NOT NULL,
 request_fingerprint text NOT NULL CHECK(request_fingerprint ~ '^[a-f0-9]{64}$'),
 source_type text NOT NULL CHECK(source_type IN ('image','video','text')),
 name text NOT NULL CHECK(length(btrim(name)) BETWEEN 8 AND 135 AND name LIKE 'SINGLE-%' AND length(btrim(substr(name,8))) BETWEEN 1 AND 128),
 input_payload jsonb NOT NULL DEFAULT '{}' CHECK(jsonb_typeof(input_payload)='object'),
 input_state text NOT NULL CHECK(input_state IN ('uploading','upload_failed','ready','deleting','deleted')),
 upload_owner uuid, upload_fence bigint NOT NULL DEFAULT 0 CHECK(upload_fence>=0),
 upload_lease_until timestamptz, upload_error_code varchar(64), upload_error_message varchar(512),
 input_expires_at timestamptz,
 created_at timestamptz NOT NULL DEFAULT clock_timestamp(), updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 UNIQUE(workspace_id,created_by,request_id), UNIQUE(id,workspace_id),
 CHECK((upload_owner IS NULL)=(upload_lease_until IS NULL)),
 CHECK((input_state='uploading')=(upload_owner IS NOT NULL)),
 CHECK(input_state<>'uploading' OR upload_fence>0),
 CHECK(input_state<>'upload_failed' OR (upload_error_code IS NOT NULL AND upload_error_message IS NOT NULL AND input_expires_at IS NULL)),
 CHECK(source_type<>'text' OR input_state NOT IN ('uploading','upload_failed')),
 CHECK(input_state NOT IN ('ready','deleting') OR CASE WHEN source_type='text'
 THEN coalesce(jsonb_typeof(input_payload->'prompt')='string' AND length(btrim(input_payload->>'prompt')) BETWEEN 1 AND 32000,false)
 ELSE coalesce(input_payload ?& ARRAY['bucket','mediaKey','selectionKey','mediaSha256','selectionSha256']
   AND jsonb_typeof(input_payload->'bucket')='string' AND length(input_payload->>'bucket') BETWEEN 3 AND 63
   AND jsonb_typeof(input_payload->'mediaKey')='string' AND workshop.safe_key(input_payload->>'mediaKey')
   AND jsonb_typeof(input_payload->'selectionKey')='string' AND workshop.safe_key(input_payload->>'selectionKey')
   AND input_payload->>'mediaKey'<>input_payload->>'selectionKey'
   AND jsonb_typeof(input_payload->'mediaSha256')='string' AND input_payload->>'mediaSha256' ~ '^[a-f0-9]{64}$'
   AND jsonb_typeof(input_payload->'selectionSha256')='string' AND input_payload->>'selectionSha256' ~ '^[a-f0-9]{64}$',false) END)
);
CREATE INDEX job_page ON generation_jobs(workspace_id,created_at DESC,id DESC);
CREATE INDEX job_source_page ON generation_jobs(workspace_id,source_type,created_at DESC,id DESC);
CREATE INDEX cleanup_due ON generation_jobs(input_expires_at,id) WHERE input_state IN ('ready','deleting') AND input_expires_at IS NOT NULL;
CREATE INDEX stalled_upload ON generation_jobs(upload_lease_until,id) WHERE input_state='uploading';

CREATE TABLE job_execute_log (
 id uuid PRIMARY KEY DEFAULT gen_random_uuid(), workspace_id uuid NOT NULL,
 job_id uuid NOT NULL, attempt_no integer NOT NULL CHECK(attempt_no>0),
 request_id uuid NOT NULL, requested_by text NOT NULL, request_fingerprint text NOT NULL CHECK(request_fingerprint ~ '^[a-f0-9]{64}$'),
 accepted_snapshot jsonb NOT NULL CHECK(jsonb_typeof(accepted_snapshot)='object' AND octet_length(accepted_snapshot::text)<=4096
    AND coalesce(accepted_snapshot->>'jobId'=job_id::text AND jsonb_typeof(accepted_snapshot->'attemptNo')='number' AND accepted_snapshot->>'attemptNo'=attempt_no::text AND accepted_snapshot->>'phase'='queued',false)),
 state text NOT NULL CHECK(state IN ('queued','submitting','running','reconciling','verifying','succeeded','failed')),
 provider_state text CHECK(provider_state IN ('accepted','running','delivering','succeeded','failed')),
 observed_state text CHECK(observed_state IN ('accepted','running','delivering','succeeded','failed','unknown','transport_error')),
 observed_at timestamptz,
 progress real CHECK(progress BETWEEN 0 AND 1), error_code varchar(64), error_message varchar(512),
 due_at timestamptz NOT NULL DEFAULT clock_timestamp(), lease_owner uuid, lease_until timestamptz,
 fence bigint NOT NULL DEFAULT 0 CHECK(fence>=0),
 admission_worker uuid, admitted_at timestamptz, released_at timestamptz,
 -- sent_at is durable intention-before-I/O; unknown submission must reconcile. NULL is only safe prior to that fence.
 sent_at timestamptz, execute_fingerprint text CHECK(execute_fingerprint IS NULL OR execute_fingerprint ~ '^[a-f0-9]{64}$'),
 CHECK(sent_at IS NULL OR execute_fingerprint IS NOT NULL), created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 updated_at timestamptz NOT NULL DEFAULT clock_timestamp(), finished_at timestamptz,
 FOREIGN KEY(job_id,workspace_id) REFERENCES generation_jobs(id,workspace_id),
 UNIQUE(job_id,attempt_no), UNIQUE(job_id,requested_by,request_id), UNIQUE(id,workspace_id),
 CHECK((lease_owner IS NULL)=(lease_until IS NULL)), CHECK(lease_owner IS NULL OR fence>0),
 CHECK((admission_worker IS NULL)=(admitted_at IS NULL)),
 CHECK(sent_at IS NULL OR (admitted_at IS NOT NULL AND sent_at>=admitted_at)),
 CHECK((observed_state IS NULL)=(observed_at IS NULL)),
 CHECK(released_at IS NULL OR (admitted_at IS NOT NULL AND released_at>=admitted_at)),
 CHECK(provider_state IS NULL OR (sent_at IS NOT NULL AND admitted_at IS NOT NULL)),
 CHECK(provider_state IS NULL OR provider_state NOT IN ('delivering','succeeded','failed') OR released_at IS NOT NULL),
 CHECK(released_at IS NULL OR coalesce(provider_state IN ('delivering','succeeded','failed'),false) OR (state='failed' AND sent_at IS NULL)),
 CHECK((state IN ('succeeded','failed'))=(finished_at IS NOT NULL)),
 CHECK(state NOT IN ('succeeded','failed') OR lease_owner IS NULL),
 CHECK(state<>'queued' OR (admitted_at IS NULL AND sent_at IS NULL AND provider_state IS NULL AND lease_owner IS NULL)),
 CHECK(state NOT IN ('submitting','running','reconciling','verifying','succeeded') OR admitted_at IS NOT NULL),
 CHECK(state NOT IN ('verifying','succeeded') OR provider_state='succeeded' AND provider_state IS NOT NULL AND released_at IS NOT NULL),
 CHECK(state<>'failed' OR (error_code IS NOT NULL AND error_message IS NOT NULL AND
       (admitted_at IS NULL OR (released_at IS NOT NULL AND (sent_at IS NULL OR coalesce(provider_state IN ('succeeded','failed'),false)))))),
 CHECK(finished_at IS NULL OR admitted_at IS NULL OR released_at IS NOT NULL)
);
CREATE UNIQUE INDEX one_live ON job_execute_log(job_id) WHERE finished_at IS NULL;
CREATE INDEX pick_due ON job_execute_log(state,due_at,id) WHERE finished_at IS NULL;
CREATE INDEX start_window ON job_execute_log(admitted_at) WHERE admitted_at IS NOT NULL;
CREATE INDEX active_admission ON job_execute_log(admission_worker,job_id) WHERE admitted_at IS NOT NULL AND released_at IS NULL;
CREATE UNIQUE INDEX retry_request_scope ON job_execute_log(workspace_id,requested_by,request_id) WHERE attempt_no>1;
CREATE INDEX attempt_latest ON job_execute_log(job_id,attempt_no DESC);

CREATE TABLE assets (
 id uuid PRIMARY KEY DEFAULT gen_random_uuid(), workspace_id uuid NOT NULL REFERENCES team_workspaces,
 created_by text NOT NULL, name text NOT NULL CHECK(length(btrim(name)) BETWEEN 8 AND 137),
 creation_request_id uuid, creation_fingerprint text,
 creation_owner uuid, creation_fence bigint NOT NULL DEFAULT 0 CHECK(creation_fence>=0),
 creation_lease_until timestamptz, creation_expires_at timestamptz, creation_prefix text,
 retired_creations jsonb NOT NULL DEFAULT '[]' CHECK(jsonb_typeof(retired_creations)='array'),
 creation_cleanup_after timestamptz, creation_error_code varchar(64), creation_error_message varchar(512),
 CHECK((creation_owner IS NULL)=(creation_lease_until IS NULL) AND (creation_owner IS NULL)=(creation_prefix IS NULL)),
 CHECK(creation_owner IS NULL OR (creation_request_id IS NOT NULL AND creation_fingerprint IS NOT NULL
    AND creation_expires_at IS NOT NULL AND creation_fence>0 AND creation_lease_until<=creation_expires_at)),
 CHECK((creation_cleanup_after IS NULL)=(retired_creations='[]'::jsonb)),
 CHECK((creation_error_code IS NULL)=(creation_error_message IS NULL)),
 CHECK(workshop.valid_retired_creations(retired_creations,id,creation_fence,creation_prefix)),
 CHECK((creation_request_id IS NULL)=(creation_fingerprint IS NULL)),
 CHECK(creation_fingerprint IS NULL OR creation_fingerprint ~ '^[a-f0-9]{64}$'),
 UNIQUE(workspace_id,created_by,creation_request_id),
 attempt_id uuid UNIQUE, source text NOT NULL CHECK(source IN ('ai','upload','assembly')),
 kind text NOT NULL CHECK(kind IN ('single','assembly')), format text NOT NULL CHECK(format IN ('glb','urdf','zip','7z','assembly_json')),
 state text NOT NULL CHECK(state IN ('staging','pending_review','saved','discarded')),
 bucket text NOT NULL CHECK(length(bucket) BETWEEN 3 AND 63),
 model_key text NOT NULL CHECK(workshop.safe_key(model_key)), preview_keys jsonb NOT NULL,
 file_manifest jsonb, -- NULL only before verified or discarded from an unsuccessful staging attempt
 assembly_dependencies jsonb NOT NULL DEFAULT '[]' CHECK(jsonb_typeof(assembly_dependencies)='array'),
 extra_files jsonb NOT NULL DEFAULT '[]' CHECK(jsonb_typeof(extra_files)='array'),
 joint_preset jsonb NOT NULL DEFAULT '{}' CHECK(jsonb_typeof(joint_preset)='object'),
 dimensions jsonb CHECK(dimensions IS NULL OR jsonb_typeof(dimensions)='object'),
 editable boolean NOT NULL DEFAULT true, published_ref text,
 scale_xyz jsonb NOT NULL DEFAULT '[1,1,1]' CHECK(workshop.valid_scale(scale_xyz)),
 revision bigint NOT NULL DEFAULT 0 CHECK(revision>=0),
 last_mutation_id uuid, last_mutation_actor text, last_mutation_fingerprint text,
 last_mutation_result jsonb CHECK(last_mutation_result IS NULL OR jsonb_typeof(last_mutation_result)='object' AND octet_length(last_mutation_result::text)<=8192),
 CHECK((last_mutation_id IS NULL)=(last_mutation_actor IS NULL) AND (last_mutation_id IS NULL)=(last_mutation_fingerprint IS NULL) AND (last_mutation_id IS NULL)=(last_mutation_result IS NULL)),
 CHECK(last_mutation_fingerprint IS NULL OR last_mutation_fingerprint ~ '^[a-f0-9]{64}$'),
 decided_by text, decided_at timestamptz, decision_request_id uuid, decision_fingerprint text,
 decision_name text,
 deleted_by text, deleted_at timestamptz,
 created_at timestamptz NOT NULL DEFAULT clock_timestamp(), updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 FOREIGN KEY(attempt_id,workspace_id) REFERENCES job_execute_log(id,workspace_id), UNIQUE(bucket,model_key),
 CHECK((source='ai')=(attempt_id IS NOT NULL)),
 CHECK(source<>'ai' OR kind='single'),
 CHECK(source<>'assembly' OR (kind='assembly' AND format='assembly_json')),
 CHECK(format<>'assembly_json' OR source='assembly'),
 CHECK((source='ai' AND state IN ('saved','discarded') AND decided_at IS NOT NULL) OR
       (state='discarded' AND file_manifest IS NULL AND decided_at IS NULL) OR
       (state NOT IN ('saved','discarded') AND decided_at IS NULL) OR (source<>'ai' AND decided_at IS NULL)),
 CHECK((decided_at IS NULL)=(decided_by IS NULL)), CHECK((decided_at IS NULL)=(decision_fingerprint IS NULL)),
 CHECK((decided_at IS NULL)=(decision_request_id IS NULL)), CHECK((decided_at IS NULL)=(decision_name IS NULL)),
 CHECK(format='assembly_json' OR assembly_dependencies='[]'::jsonb),
 CHECK(decision_fingerprint IS NULL OR decision_fingerprint ~ '^[a-f0-9]{64}$'),
 CHECK(decision_name IS NULL OR (decision_name LIKE 'SINGLE-%' AND length(btrim(substr(decision_name,8))) BETWEEN 1 AND 128)),
 CHECK((deleted_at IS NULL)=(deleted_by IS NULL)), CHECK(deleted_at IS NULL OR state='saved'),
 CHECK(state<>'pending_review' OR source='ai'),
 CHECK((source<>'ai' AND state='staging')=(creation_owner IS NOT NULL)),
 CHECK(source='ai' OR (state<>'staging' OR file_manifest IS NULL)),
 CHECK(source<>'ai' OR (creation_fence=0 AND retired_creations='[]'::jsonb AND creation_expires_at IS NULL AND creation_error_code IS NULL)),
 CHECK(source='ai' OR state<>'discarded' OR (file_manifest IS NULL AND creation_request_id IS NOT NULL
    AND creation_expires_at IS NOT NULL AND creation_error_code IS NOT NULL AND creation_fence>0)),
 CHECK(creation_owner IS NULL OR (creation_error_code IS NULL AND
    workshop.valid_creation_path(creation_prefix,id,creation_fence,model_key,preview_keys))),
 CHECK(workshop.valid_view_keys(preview_keys,model_key)),
 CHECK(workshop.valid_extra_files(extra_files,assembly_dependencies,model_key,preview_keys)),
 CHECK(file_manifest IS NULL OR workshop.valid_manifest(file_manifest,model_key,preview_keys,format)),
 CHECK(state NOT IN ('pending_review','saved') OR file_manifest IS NOT NULL),
 CHECK((kind='single' AND name LIKE 'SINGLE-%' AND length(btrim(substr(name,8))) BETWEEN 1 AND 128) OR (kind='assembly' AND name LIKE 'ASSEMBLY-%' AND length(btrim(substr(name,10))) BETWEEN 1 AND 128))
);
CREATE UNIQUE INDEX decision_request_scope ON assets(workspace_id,decided_by,decision_request_id) WHERE decision_request_id IS NOT NULL;
CREATE INDEX asset_page ON assets(workspace_id,updated_at DESC,id DESC) WHERE state='saved' AND deleted_at IS NULL;
CREATE INDEX asset_creation_expired ON assets(creation_lease_until,id) WHERE source<>'ai' AND state='staging';
CREATE INDEX asset_creation_gc ON assets(creation_cleanup_after,id) WHERE creation_cleanup_after IS NOT NULL;

CREATE TABLE asset_write_ops (
 id uuid PRIMARY KEY DEFAULT gen_random_uuid(), asset_id uuid NOT NULL REFERENCES assets,
 request_id uuid NOT NULL, requested_by text NOT NULL, request_fingerprint text NOT NULL CHECK(request_fingerprint ~ '^[a-f0-9]{64}$'),
 state text NOT NULL CHECK(state IN ('prepared','writing','needs_reconcile','done','failed')),
 previous_revision bigint NOT NULL CHECK(previous_revision>=0),
 previous_manifest jsonb NOT NULL CHECK(jsonb_typeof(previous_manifest)='object'),
 target_manifest jsonb NOT NULL CHECK(jsonb_typeof(target_manifest)='object'),
 previous_dependencies jsonb NOT NULL DEFAULT '[]' CHECK(jsonb_typeof(previous_dependencies)='array'),
 target_dependencies jsonb NOT NULL DEFAULT '[]' CHECK(jsonb_typeof(target_dependencies)='array'),
 previous_extra_files jsonb NOT NULL DEFAULT '[]' CHECK(jsonb_typeof(previous_extra_files)='array'),
 target_extra_files jsonb NOT NULL DEFAULT '[]' CHECK(jsonb_typeof(target_extra_files)='array'),
 previous_metadata jsonb NOT NULL DEFAULT '{}' CHECK(jsonb_typeof(previous_metadata)='object'),
 target_metadata jsonb NOT NULL DEFAULT '{}' CHECK(jsonb_typeof(target_metadata)='object'),
 -- Candidate output/staging plan; one immutable set, unique operation prefix, never reused.
 staging_map jsonb NOT NULL CHECK(jsonb_typeof(staging_map)='object'),
 gc_after timestamptz, gc_done_at timestamptz,
 -- per-object progress/hashes/PUT observations, not a second user-visible asset version.
 observations jsonb NOT NULL DEFAULT '{}' CHECK(jsonb_typeof(observations)='object'),
 lease_owner uuid, lease_until timestamptz, fence bigint NOT NULL DEFAULT 0 CHECK(fence>=0),
 error_code varchar(64), error_message varchar(512),
 created_at timestamptz NOT NULL DEFAULT clock_timestamp(), updated_at timestamptz NOT NULL DEFAULT clock_timestamp(), finished_at timestamptz,
 UNIQUE(asset_id,requested_by,request_id),
 CHECK((lease_owner IS NULL)=(lease_until IS NULL)), CHECK(lease_owner IS NULL OR fence>0),
 CHECK((state IN ('done','failed'))=(finished_at IS NOT NULL)),
 CHECK(state NOT IN ('done','failed') OR lease_owner IS NULL),
 CHECK(state<>'failed' OR (error_code IS NOT NULL AND error_message IS NOT NULL)),
 CHECK(gc_after IS NULL OR finished_at IS NOT NULL AND gc_after>=finished_at),
 CHECK(gc_done_at IS NULL OR gc_after IS NOT NULL AND gc_done_at>=gc_after)
);
CREATE UNIQUE INDEX one_write ON asset_write_ops(asset_id) WHERE state IN ('prepared','writing','needs_reconcile');
CREATE INDEX write_recover ON asset_write_ops(updated_at,id) WHERE state IN ('prepared','writing','needs_reconcile');
CREATE INDEX retired_gc ON asset_write_ops(gc_after,id) WHERE gc_after IS NOT NULL AND gc_done_at IS NULL;

CREATE TABLE common_configs (
 id uuid PRIMARY KEY DEFAULT gen_random_uuid(), config_group text NOT NULL CHECK(config_group ~ '^[a-z][a-z0-9_]{0,63}$'),
 config_key text NOT NULL CHECK(config_key ~ '^[a-z0-9][a-z0-9_-]{0,127}$'), value_json jsonb NOT NULL CHECK(jsonb_typeof(value_json)='object'),
 revision bigint NOT NULL DEFAULT 0 CHECK(revision>=0),
 last_mutation_id uuid, last_mutation_actor text, last_mutation_fingerprint text,
 last_mutation_result jsonb CHECK(last_mutation_result IS NULL OR jsonb_typeof(last_mutation_result)='object' AND octet_length(last_mutation_result::text)<=8192),
 CHECK((last_mutation_id IS NULL)=(last_mutation_actor IS NULL) AND (last_mutation_id IS NULL)=(last_mutation_fingerprint IS NULL) AND (last_mutation_id IS NULL)=(last_mutation_result IS NULL)),
 CHECK(last_mutation_fingerprint IS NULL OR last_mutation_fingerprint ~ '^[a-f0-9]{64}$'),
 created_by text NOT NULL, created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 updated_by text NOT NULL, updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 deleted_by text, deleted_at timestamptz,
 CHECK((deleted_at IS NULL)=(deleted_by IS NULL)),
 CHECK(config_group NOT IN ('vendor','category') OR coalesce(jsonb_typeof(value_json->'displayName')='string'
    AND length(btrim(value_json->>'displayName')) BETWEEN 1 AND 256,false)),
 UNIQUE(config_group,config_key), UNIQUE(id,config_group)
);
CREATE INDEX active_configs ON common_configs(config_group,config_key) WHERE deleted_at IS NULL;

CREATE TABLE robot_library_assets (
 id uuid PRIMARY KEY DEFAULT gen_random_uuid(), vendor_id uuid NOT NULL, category_id uuid NOT NULL,
 vendor_group text GENERATED ALWAYS AS ('vendor'::text) STORED,
 category_group text GENERATED ALWAYS AS ('category'::text) STORED,
 FOREIGN KEY(vendor_id,vendor_group) REFERENCES common_configs(id,config_group),
 FOREIGN KEY(category_id,category_group) REFERENCES common_configs(id,config_group),
 name text NOT NULL CHECK(length(btrim(name)) BETWEEN 1 AND 256),
 format text NOT NULL CHECK(format IN ('glb','urdf','zip','7z')),
 bucket text NOT NULL CHECK(length(bucket) BETWEEN 3 AND 63),
 model_key text NOT NULL CHECK(workshop.safe_key(model_key)), preview_keys jsonb NOT NULL,
 file_manifest jsonb,
 creation_state text NOT NULL DEFAULT 'ready' CHECK(creation_state IN ('staging','ready','failed')),
 extra_files jsonb NOT NULL DEFAULT '[]' CHECK(jsonb_typeof(extra_files)='array'),
 reference_url text CHECK(reference_url IS NULL OR (length(reference_url)<=2048 AND reference_url ~ '^https?://')),
 visible boolean NOT NULL DEFAULT false, visibility_changed_by text, visibility_changed_at timestamptz,
 CHECK((visibility_changed_by IS NULL)=(visibility_changed_at IS NULL)), CHECK(NOT visible OR visibility_changed_at IS NOT NULL),
 created_by text NOT NULL, created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 creation_request_id uuid, creation_fingerprint text,
 creation_owner uuid, creation_fence bigint NOT NULL DEFAULT 0 CHECK(creation_fence>=0),
 creation_lease_until timestamptz, creation_expires_at timestamptz, creation_prefix text,
 retired_creations jsonb NOT NULL DEFAULT '[]' CHECK(jsonb_typeof(retired_creations)='array'),
 creation_cleanup_after timestamptz, creation_error_code varchar(64), creation_error_message varchar(512),
 CHECK((creation_owner IS NULL)=(creation_lease_until IS NULL) AND (creation_owner IS NULL)=(creation_prefix IS NULL)),
 CHECK(creation_owner IS NULL OR (creation_request_id IS NOT NULL AND creation_fingerprint IS NOT NULL
    AND creation_expires_at IS NOT NULL AND creation_fence>0 AND creation_lease_until<=creation_expires_at)),
 CHECK((creation_cleanup_after IS NULL)=(retired_creations='[]'::jsonb)),
 CHECK((creation_error_code IS NULL)=(creation_error_message IS NULL)),
 CHECK(workshop.valid_retired_creations(retired_creations,id,creation_fence,creation_prefix)),
 CHECK((creation_request_id IS NULL)=(creation_fingerprint IS NULL)),
 CHECK(creation_fingerprint IS NULL OR creation_fingerprint ~ '^[a-f0-9]{64}$'),
 UNIQUE(created_by,creation_request_id),
 updated_by text NOT NULL, updated_at timestamptz NOT NULL DEFAULT clock_timestamp(), revision bigint NOT NULL DEFAULT 0 CHECK(revision>=0),
 last_mutation_id uuid, last_mutation_actor text, last_mutation_fingerprint text,
 last_mutation_result jsonb CHECK(last_mutation_result IS NULL OR jsonb_typeof(last_mutation_result)='object' AND octet_length(last_mutation_result::text)<=8192),
 CHECK((last_mutation_id IS NULL)=(last_mutation_actor IS NULL) AND (last_mutation_id IS NULL)=(last_mutation_fingerprint IS NULL) AND (last_mutation_id IS NULL)=(last_mutation_result IS NULL)),
 CHECK(last_mutation_fingerprint IS NULL OR last_mutation_fingerprint ~ '^[a-f0-9]{64}$'),
 deleted_by text, deleted_at timestamptz,
 CHECK((deleted_at IS NULL)=(deleted_by IS NULL)), CHECK(deleted_at IS NULL OR NOT visible),
 UNIQUE(bucket,model_key),
 CHECK(workshop.valid_view_keys(preview_keys,model_key)),
 CHECK((creation_state='staging')=(creation_owner IS NOT NULL)),
 CHECK((creation_state='ready')=(file_manifest IS NOT NULL)),
 CHECK(file_manifest IS NULL OR workshop.valid_manifest(file_manifest,model_key,preview_keys,format)),
 CHECK(NOT visible OR creation_state='ready'),
 CHECK(creation_state<>'failed' OR (creation_request_id IS NOT NULL AND creation_expires_at IS NOT NULL
   AND creation_fence>0 AND creation_error_code IS NOT NULL)),
 CHECK(creation_owner IS NULL OR (creation_error_code IS NULL AND
    workshop.valid_creation_path(creation_prefix,id,creation_fence,model_key,preview_keys))),
 CHECK(workshop.valid_extra_files(extra_files,'[]'::jsonb,model_key,preview_keys))
);
CREATE INDEX library_facet ON robot_library_assets(category_id,vendor_id,created_at DESC,id DESC) WHERE deleted_at IS NULL AND visible;
CREATE INDEX library_vendor ON robot_library_assets(vendor_id,created_at DESC,id DESC) WHERE deleted_at IS NULL AND visible;
CREATE INDEX library_creation_expired ON robot_library_assets(creation_lease_until,id) WHERE creation_state='staging';
CREATE INDEX library_creation_gc ON robot_library_assets(creation_cleanup_after,id) WHERE creation_cleanup_after IS NOT NULL;
COMMIT;
