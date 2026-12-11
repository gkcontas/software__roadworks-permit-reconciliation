CREATE ROLE analyst LOGIN;
CREATE ROLE reader LOGIN;
CREATE SCHEMA archive;
CREATE TABLE archive.delivery (
    delivery_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    envelope jsonb NOT NULL
);
GRANT USAGE ON SCHEMA archive TO analyst;
GRANT SELECT ON archive.delivery TO analyst;

CREATE SCHEMA registry AUTHORIZATION analyst;
CREATE SCHEMA dispatch;
GRANT USAGE ON SCHEMA registry, dispatch TO reader, analyst;
GRANT CREATE ON SCHEMA dispatch TO analyst;

SET ROLE analyst;
CREATE TABLE registry.entity (
    object_type text,
    object_reference text,
    PRIMARY KEY (object_type, object_reference)
);
CREATE TABLE registry.notice (
    notice_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    object_type text,
    object_reference text,
    event_reference bigint,
    event_type text,
    event_time timestamptz,
    object_data jsonb
);
GRANT SELECT ON registry.entity, registry.notice TO reader;
RESET ROLE;

CREATE TABLE dispatch.flag (
    flag_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    notice_id bigint NOT NULL REFERENCES registry.notice,
    reason text NOT NULL
);
GRANT SELECT, UPDATE(notice_id) ON dispatch.flag TO analyst;
CREATE VIEW dispatch.case_log AS
SELECT f.flag_id, f.reason, n.notice_id, n.object_type, n.object_reference,
       n.event_reference, n.event_type
FROM dispatch.flag f JOIN registry.notice n USING (notice_id);
GRANT SELECT ON dispatch.case_log TO analyst, reader;

SET ROLE analyst;
CREATE TYPE dispatch.handover_row AS (
    permit_reference_number text,
    highway_authority_swa_code text,
    highway_authority text,
    usrn text,
    street_name text,
    town text,
    work_category text,
    authorization_state text,
    authorization_effective text,
    effective_work_status text,
    matching_in_force_notice_observed text,
    section58_extent text,
    section58_duration text,
    section58_references text,
    section58_decisive_events text,
    decisive_auth_event text,
    decisive_work_event text,
    alerts text,
    proposed_start text,
    proposed_end text,
    actual_start_known text,
    actual_end_known text,
    events_known text,
    coordination_count text,
    contact_permit text,
    overlap_from text,
    overlap_until text,
    own_approval_event text,
    contact_approval_event text
);
CREATE FUNCTION dispatch.handover(timestamptz) RETURNS SETOF dispatch.handover_row
LANGUAGE sql AS $$ SELECT NULL::dispatch.handover_row WHERE false $$;
GRANT EXECUTE ON FUNCTION dispatch.handover(timestamptz) TO reader;
RESET ROLE;
