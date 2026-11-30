-- Additive receipt-bound protocol; existing aggregate guards stay unchanged.
-- Reading helpers are VOLATILE: every post-lock read needs a fresh RC snapshot.
CREATE FUNCTION wms.native_origin_require(ok boolean, message text) RETURNS void
LANGUAGE plpgsql IMMUTABLE AS $$ BEGIN
  IF ok IS DISTINCT FROM true THEN
    RAISE EXCEPTION '%', message USING ERRCODE='23514';
  END IF;
END $$;

CREATE FUNCTION wms.native_origin_keys(value jsonb, keys text[]) RETURNS boolean
LANGUAGE sql IMMUTABLE AS $$
  SELECT jsonb_typeof(value)='object' AND value ?& keys AND value-keys='{}'::jsonb
$$;

CREATE FUNCTION wms.native_origin_id(value jsonb) RETURNS integer
LANGUAGE plpgsql IMMUTABLE AS $$ BEGIN
  PERFORM wms.native_origin_require(jsonb_typeof(value)='number'
    AND value::text ~ '^[1-9][0-9]*$' AND length(value::text)<=10, 'Invalid native origin ID');
  PERFORM wms.native_origin_require((value::text)::numeric<=2147483647, 'Native origin ID outside range');
  RETURN (value::text)::integer;
END $$;

CREATE FUNCTION wms.native_origin_qty(value jsonb) RETURNS numeric
LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE amount numeric;
BEGIN
  PERFORM wms.native_origin_require(jsonb_typeof(value)='string'
    AND (value#>>'{}') ~ '^(0|[1-9][0-9]*)\.[0-9]{2}$'
    AND length(value#>>'{}')<=15, 'Invalid native origin quantity');
  amount:=(value#>>'{}')::numeric;
  PERFORM wms.native_origin_require(amount>0 AND amount<1000000000000, 'Native origin quantity outside range');
  RETURN amount;
END $$;

CREATE FUNCTION wms.native_origin_lock_name(p_name text) RETURNS void
LANGUAGE plpgsql AS $$ BEGIN
  IF current_setting('transaction_isolation') <> 'read committed' THEN
    RAISE EXCEPTION 'Native origin writes require READ COMMITTED' USING ERRCODE='25001';
  END IF;
  PERFORM wms.native_origin_require(p_name IS NOT NULL AND length(p_name)<=128,
    'Exact native origin warehouse name is required');
  PERFORM pg_advisory_xact_lock(hashtextextended('wms.origin-name.v1:' || p_name, 0));
END $$;

CREATE FUNCTION wms.native_origin_lock_names(p_old text, p_new text) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE place text;
BEGIN
  FOR place IN SELECT value FROM unnest(ARRAY[p_old,p_new]) names(value)
    WHERE value IS NOT NULL GROUP BY value ORDER BY value COLLATE "C"
  LOOP PERFORM wms.native_origin_lock_name(place); END LOOP;
END $$;

CREATE FUNCTION wms.native_origin_lock_snapshot(snap jsonb) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE place text;
BEGIN
  PERFORM wms.native_origin_require(jsonb_typeof(snap->'allocations')='array'
    AND jsonb_array_length(snap->'allocations')>0, 'Reservation allocations are required');
  PERFORM wms.native_origin_require(NOT EXISTS(
    SELECT 1 FROM jsonb_array_elements(snap->'allocations') a
    WHERE jsonb_typeof(a->'warehouse') IS DISTINCT FROM 'string'
      OR length(btrim(a->>'warehouse'))=0 OR length(a->>'warehouse')>128),
    'Exact reservation warehouse names are required');
  FOR place IN SELECT a->>'warehouse' FROM jsonb_array_elements(snap->'allocations') a
    GROUP BY a->>'warehouse' ORDER BY (a->>'warehouse') COLLATE "C"
  LOOP PERFORM wms.native_origin_lock_name(place); END LOOP;
END $$;

CREATE FUNCTION wms.native_origin_history_exists(p_org integer, p_name text) RETURNS boolean
LANGUAGE sql VOLATILE AS $$
  SELECT EXISTS(SELECT 1 FROM wms.stock_movement m WHERE m.warehouse=p_name
      AND (m.organization_id=p_org OR m.organization_id IS NULL))
    OR EXISTS(SELECT 1 FROM wms.receipt r WHERE r.warehouse=p_name
      AND (r.organization_id=p_org OR r.organization_id IS NULL))
    OR EXISTS(SELECT 1 FROM wms.invoice_reservation r,
      LATERAL jsonb_array_elements(r.snapshot::jsonb->'allocations') a
      WHERE r.organization_id=p_org AND a->>'warehouse'=p_name)
    OR EXISTS(SELECT 1 FROM wms.reservation_version v
      WHERE v.organization_id=p_org AND v.warehouse=p_name)
$$;

CREATE FUNCTION wms.native_origin_policy_matches(p_org integer, policy jsonb) RETURNS boolean
LANGUAGE plpgsql AS $$
DECLARE entry jsonb; wid integer; prior integer:=0;
BEGIN
  PERFORM wms.native_origin_require(p_org>0 AND wms.native_origin_keys(policy,ARRAY['version','warehouses'])
    AND wms.native_origin_id(policy->'version')=1 AND jsonb_typeof(policy->'warehouses')='array'
    AND jsonb_array_length(policy->'warehouses')>0, 'Malformed native origin policy');
  FOR entry IN SELECT value FROM jsonb_array_elements(policy->'warehouses') WITH ORDINALITY e(value,n) ORDER BY n LOOP
    PERFORM wms.native_origin_require(wms.native_origin_keys(entry,ARRAY['warehouse_id','name','mode'])
      AND jsonb_typeof(entry->'name')='string' AND length(btrim(entry->>'name'))>0
      AND length(entry->>'name')<=128 AND entry->>'mode' IN ('legacy','receipt_bound_v1'),
      'Malformed native origin policy entry');
    wid:=wms.native_origin_id(entry->'warehouse_id');
    PERFORM wms.native_origin_require(wid>prior AND EXISTS(SELECT 1 FROM wms.warehouse_directory d
      WHERE d.id=wid AND d.organization_id=p_org AND d.name=entry->>'name'
        AND d.origin_tracking_required=(entry->>'mode'='receipt_bound_v1')),
      'Native origin warehouse identity or policy changed');
    prior:=wid;
  END LOOP;
  PERFORM wms.native_origin_require((SELECT count(DISTINCT e->>'name')
    FROM jsonb_array_elements(policy->'warehouses') e)=jsonb_array_length(policy->'warehouses'),
    'Native origin policy repeats a warehouse');
  RETURN true;
END $$;

CREATE FUNCTION wms.native_origin_guard_warehouse() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE referenced boolean;
BEGIN
  IF TG_OP='INSERT' THEN PERFORM wms.native_origin_lock_names(NULL,NEW.name);
  ELSIF TG_OP='DELETE' THEN PERFORM wms.native_origin_lock_names(OLD.name,NULL);
  ELSE PERFORM wms.native_origin_lock_names(OLD.name,NEW.name); END IF;
  IF TG_OP<>'INSERT' THEN
    SELECT EXISTS(SELECT 1 FROM wms.invoice_reservation r,
      LATERAL jsonb_array_elements(r.snapshot::jsonb->'origin_policy'->'warehouses') p
      WHERE p->'warehouse_id'=to_jsonb(OLD.id)) INTO referenced;
    IF TG_OP='DELETE' THEN
      PERFORM wms.native_origin_require(NOT OLD.origin_tracking_required AND NOT referenced,
        'Native origin warehouse identity is immutable');
      RETURN OLD;
    END IF;
    PERFORM wms.native_origin_require(NOT OLD.origin_tracking_required OR NEW.origin_tracking_required,
      'Native origin policy cannot be reset');
    IF OLD.origin_tracking_required OR NEW.origin_tracking_required OR referenced THEN
      PERFORM wms.native_origin_require(ROW(OLD.id,OLD.organization_id,OLD.name)
        IS NOT DISTINCT FROM ROW(NEW.id,NEW.organization_id,NEW.name),
        'Native origin and frozen mixed warehouse identities are immutable');
    END IF;
  END IF;
  IF NEW.origin_tracking_required AND (TG_OP='INSERT' OR NOT OLD.origin_tracking_required) THEN
    PERFORM wms.native_origin_require(NOT wms.native_origin_history_exists(NEW.organization_id,NEW.name),
      'Native origin policy requires a new empty warehouse');
  END IF;
  RETURN NEW;
END $$;

CREATE FUNCTION wms.native_origin_guard_receipt() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE strict_old boolean; strict_new boolean;
BEGIN
  IF TG_OP='INSERT' THEN PERFORM wms.native_origin_lock_names(NULL,NEW.warehouse);
  ELSIF TG_OP='DELETE' THEN PERFORM wms.native_origin_lock_names(OLD.warehouse,NULL);
  ELSE PERFORM wms.native_origin_lock_names(OLD.warehouse,NEW.warehouse); END IF;
  IF TG_OP<>'INSERT' THEN
    SELECT EXISTS(SELECT 1 FROM wms.warehouse_directory d WHERE d.origin_tracking_required
      AND d.name=OLD.warehouse AND (OLD.organization_id IS NULL OR d.organization_id=OLD.organization_id)) INTO strict_old;
  END IF;
  IF TG_OP='DELETE' THEN
    PERFORM wms.native_origin_require(NOT strict_old,'Strict origin receipt history is immutable'); RETURN OLD;
  END IF;
  SELECT EXISTS(SELECT 1 FROM wms.warehouse_directory d WHERE d.origin_tracking_required
    AND d.name=NEW.warehouse AND (NEW.organization_id IS NULL OR d.organization_id=NEW.organization_id)) INTO strict_new;
  IF strict_new THEN
    PERFORM wms.native_origin_require(NEW.organization_id>0 AND NEW.source='procurement',
      'Strict origin receipts require an owned procurement basis');
  END IF;
  IF TG_OP='UPDATE' AND (strict_old OR strict_new) THEN
    PERFORM wms.native_origin_require(ROW(NEW.id,NEW.organization_id,NEW.warehouse,NEW.source)
      IS NOT DISTINCT FROM ROW(OLD.id,OLD.organization_id,OLD.warehouse,OLD.source),
      'Strict origin receipt scope is immutable');
  END IF;
  RETURN NEW;
END $$;

CREATE FUNCTION wms.native_origin_validate_receipt_movement(p_id integer) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE m wms.stock_movement; l wms.receipt_line; r wms.receipt;
BEGIN
  SELECT * INTO m FROM wms.stock_movement WHERE id=p_id;
  SELECT * INTO l FROM wms.receipt_line WHERE id=m.receipt_line_id;
  SELECT * INTO r FROM wms.receipt WHERE id=l.receipt_id;
  PERFORM wms.native_origin_require(m.id IS NOT NULL AND m.organization_id>0
    AND m.kind='in' AND m.reason='receipt' AND l.id IS NOT NULL AND r.id IS NOT NULL
    AND r.organization_id=m.organization_id AND r.source='procurement' AND r.status='accepted'
    AND r.warehouse=m.warehouse AND l.sku_code=m.sku_code AND l.accepted_qty>0
    AND m.qty=l.accepted_qty AND m.batch_ref IS NOT DISTINCT FROM l.batch_ref
    AND m.location_id IS NOT DISTINCT FROM l.location_id AND m.doc_ref=r.number
    AND EXISTS(SELECT 1 FROM wms.primary_receipt_binding b,
      LATERAL jsonb_array_elements(b.line_bindings::jsonb) e
      WHERE b.receipt_id=r.id AND b.organization_id=m.organization_id
        AND e->'receipt_line_id'=to_jsonb(l.id) AND e->>'sku_code'=l.sku_code),
    'Native origin must be a positive accepted procurement QC receipt line');
END $$;

CREATE FUNCTION wms.native_origin_validate_slices(slices jsonb, amount numeric,
  p_org integer, p_warehouse integer, p_name text, p_sku text) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE slice jsonb; mid integer; lid integer; previous integer:=0; total numeric:=0; seen integer[]:='{}'; m wms.stock_movement;
BEGIN
  PERFORM wms.native_origin_require(jsonb_typeof(slices)='array' AND jsonb_array_length(slices)>0
    AND EXISTS(SELECT 1 FROM wms.warehouse_directory WHERE id=p_warehouse AND organization_id=p_org
      AND name=p_name AND origin_tracking_required), 'Native origin slices require a strict warehouse');
  FOR slice IN SELECT value FROM jsonb_array_elements(slices) WITH ORDINALITY e(value,n) ORDER BY n LOOP
    PERFORM wms.native_origin_require(wms.native_origin_keys(slice,ARRAY['source_movement_id','receipt_line_id','qty']),
      'Native origin slice shape changed');
    mid:=wms.native_origin_id(slice->'source_movement_id'); lid:=wms.native_origin_id(slice->'receipt_line_id');
    PERFORM wms.native_origin_require(mid>previous AND NOT lid=ANY(seen), 'Native origin slices must be sorted and unique');
    previous:=mid; seen:=array_append(seen,lid); total:=total+wms.native_origin_qty(slice->'qty');
    PERFORM wms.native_origin_validate_receipt_movement(mid);
    SELECT * INTO m FROM wms.stock_movement WHERE id=mid;
    PERFORM wms.native_origin_require(m.receipt_line_id=lid AND m.organization_id=p_org
      AND m.warehouse=p_name AND m.sku_code=p_sku, 'Native origin slice crosses its receipt or scope');
  END LOOP;
  PERFORM wms.native_origin_require(total=amount, 'Native origin slice total differs from quantity');
END $$;

CREATE FUNCTION wms.native_origin_subtract_slices(remaining jsonb, consumed jsonb) RETURNS jsonb
LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE used jsonb; prior jsonb; result jsonb;
BEGIN
  FOR used IN SELECT value FROM jsonb_array_elements(consumed) LOOP
    SELECT value INTO prior FROM jsonb_array_elements(remaining)
      WHERE value->'source_movement_id'=used->'source_movement_id';
    PERFORM wms.native_origin_require(prior IS NOT NULL AND prior->'receipt_line_id'=used->'receipt_line_id'
      AND (prior->>'qty')::numeric >= (used->>'qty')::numeric,
      'Native origin slice is unreserved, already issued or already released');
  END LOOP;
  SELECT coalesce(jsonb_agg(jsonb_build_object('source_movement_id',r->'source_movement_id',
    'receipt_line_id',r->'receipt_line_id','qty',left_qty::numeric(14,2)::text)
    ORDER BY (r->>'source_movement_id')::integer),'[]'::jsonb) INTO result
  FROM (SELECT r, (r->>'qty')::numeric-coalesce((SELECT (c->>'qty')::numeric
    FROM jsonb_array_elements(consumed) c WHERE c->'source_movement_id'=r->'source_movement_id'),0) left_qty
    FROM jsonb_array_elements(remaining) r) x WHERE left_qty>0;
  RETURN result;
END $$;

CREATE FUNCTION wms.native_origin_validate_reservation(p_document integer) RETURNS boolean
LANGUAGE plpgsql AS $$
DECLARE r wms.invoice_reservation; snap jsonb; a jsonb; policy jsonb; expected jsonb;
  prior_line integer:=0; prior_name text:=''; line_no integer; names text[]; strict_now boolean;
BEGIN
  SELECT * INTO r FROM wms.invoice_reservation WHERE document_id=p_document;
  PERFORM wms.native_origin_require(r.document_id IS NOT NULL,'Native origin reservation is missing');
  snap:=r.snapshot::jsonb;
  PERFORM wms.native_origin_lock_snapshot(snap);
  SELECT array_agg(DISTINCT x->>'warehouse') INTO names FROM jsonb_array_elements(snap->'allocations') x;
  SELECT EXISTS(SELECT 1 FROM wms.warehouse_directory WHERE organization_id=r.organization_id
    AND name=ANY(names) AND origin_tracking_required) INTO strict_now;
  IF NOT snap ? 'origin_policy' THEN
    PERFORM wms.native_origin_require(NOT strict_now AND NOT snap ? 'command_digest'
      AND NOT snap ? 'command' AND NOT EXISTS(SELECT 1 FROM jsonb_array_elements(snap->'allocations') x
        WHERE x ?| ARRAY['origin_slices','warehouse_id']), 'Native origin reservation markers are missing');
    RETURN false; -- Preserve the legacy shape and its historical spaced hash.
  END IF;
  PERFORM wms.native_origin_require(strict_now AND wms.native_origin_policy_matches(r.organization_id,snap->'origin_policy')
    AND wms.native_origin_keys(snap,ARRAY['document_id','organization_id','version','content_sha256','allocations',
      'evidence','physical_basis','origin_policy','command','command_digest'])
    AND snap->'document_id'=to_jsonb(r.document_id) AND snap->'organization_id'=to_jsonb(r.organization_id)
    AND r.digest=accounting.financial_sha(snap) AND snap->>'content_sha256' ~ '^[0-9a-f]{64}$'
    AND jsonb_typeof(snap->'evidence')='string' AND length(btrim(snap->>'evidence')) BETWEEN 1 AND 1000,
    'Native origin reservation identity or full digest is invalid');
  PERFORM wms.native_origin_id(snap->'version');
  PERFORM wms.native_origin_require((SELECT array_agg(x->>'name' ORDER BY x->>'name')
      FROM jsonb_array_elements(snap->'origin_policy'->'warehouses') x)
    IS NOT DISTINCT FROM (SELECT array_agg(n ORDER BY n) FROM unnest(names) n)
    AND wms.native_origin_keys(snap->'physical_basis',names)
    AND wms.native_origin_keys(r.execution_modes::jsonb,names)
    AND NOT EXISTS(SELECT 1 FROM jsonb_each(r.execution_modes::jsonb) x WHERE jsonb_typeof(x.value)<>'boolean'),
    'Native origin frozen maps must cover exactly the reservation warehouses');
  expected:=jsonb_build_object('organization_id',r.organization_id,'document_id',r.document_id,
    'version',snap->'version','content_sha256',snap->'content_sha256','journal_complete',true,
    'evidence',snap->'evidence','allocations',snap->'allocations','origin_policy',snap->'origin_policy');
  PERFORM wms.native_origin_require(snap->'command'=expected
    AND snap->>'command_digest'=accounting.financial_sha(expected), 'Native origin reservation command differs from snapshot');
  FOR a IN SELECT value FROM jsonb_array_elements(snap->'allocations') WITH ORDINALITY e(value,n) ORDER BY n LOOP
    line_no:=wms.native_origin_id(a->'line_no');
    PERFORM wms.native_origin_require(line_no>prior_line OR (line_no=prior_line AND a->>'warehouse' COLLATE "C">prior_name COLLATE "C"),
      'Native origin allocations must be sorted and unique');
    prior_line:=line_no; prior_name:=a->>'warehouse';
    PERFORM wms.native_origin_require(jsonb_typeof(a->'sku_code')='string' AND length(a->>'sku_code') BETWEEN 1 AND 64
      AND a->>'source'='invoice:'||r.document_id::text||':'||line_no::text||':'||
        left(encode(sha256(convert_to(a->>'warehouse','UTF8')),'hex'),32), 'Native origin allocation identity is invalid');
    SELECT value INTO policy FROM jsonb_array_elements(snap->'origin_policy'->'warehouses') WHERE value->>'name'=a->>'warehouse';
    IF policy->>'mode'='receipt_bound_v1' THEN
      PERFORM wms.native_origin_require(wms.native_origin_keys(a,ARRAY['line_no','sku_code','warehouse','qty','source','warehouse_id','origin_slices'])
        AND a->'warehouse_id'=policy->'warehouse_id','Native origin allocation shape or warehouse changed');
      PERFORM wms.native_origin_validate_slices(a->'origin_slices',wms.native_origin_qty(a->'qty'),
        r.organization_id,wms.native_origin_id(a->'warehouse_id'),a->>'warehouse',a->>'sku_code');
    ELSE
      PERFORM wms.native_origin_require(wms.native_origin_keys(a,ARRAY['line_no','sku_code','warehouse','qty','source']),
        'Legacy allocation subshape changed');
      PERFORM wms.native_origin_qty(a->'qty');
    END IF;
  END LOOP;
  RETURN true;
END $$;


-- Reconstruct only the immutable part of the pre-command review. Task/event
-- presentation may legitimately change later, but versions and origin slices cannot.
CREATE FUNCTION wms.native_origin_validate_before(p_document integer, p_kind text, p_id integer, snap jsonb) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE r wms.invoice_reservation; a jsonb; prior record; v wms.reservation_version;
  remaining jsonb; versions jsonb:='[]'; origins jsonb:='[]'; expected jsonb;
BEGIN
  SELECT * INTO STRICT r FROM wms.invoice_reservation WHERE document_id=p_document;
  FOR a IN SELECT value FROM jsonb_array_elements(r.snapshot::jsonb->'allocations') ORDER BY value->>'source' COLLATE "C" LOOP
    SELECT * INTO v FROM wms.reservation_version WHERE source=a->>'source' AND organization_id=r.organization_id AND version=1;
    PERFORM wms.native_origin_require(v.id IS NOT NULL,'Native origin initial reservation version is missing');
    remaining:=a->'origin_slices';
    FOR prior IN SELECT p.id, e FROM wms.physical_shipment_act p,
      LATERAL jsonb_array_elements(p.snapshot::jsonb->'lines') e
      WHERE p.document_id=p_document AND e->>'source'=a->>'source'
        AND (p_kind='remainder' OR (p_kind='shipment' AND p.id<p_id)) ORDER BY p.id
    LOOP
      PERFORM wms.native_origin_require(prior.e->'before_id'=to_jsonb(v.id),
        'Native origin shipment ordering differs from version chain');
      SELECT * INTO v FROM wms.reservation_version WHERE id=wms.native_origin_id(prior.e->'after_id');
      IF a ? 'origin_slices' THEN
        remaining:=wms.native_origin_subtract_slices(remaining,prior.e->'origin_slices');
      END IF;
    END LOOP;
    versions:=versions||jsonb_build_array(jsonb_build_object('id',v.id,'source',v.source,'version',v.version,
      'sku_code',v.sku_code,'warehouse',v.warehouse,'qty',v.qty::numeric(14,2)::text));
    IF a ? 'origin_slices' THEN
      origins:=origins||jsonb_build_array(jsonb_build_object('source',a->'source','slices',remaining));
    END IF;
  END LOOP;
  PERFORM wms.native_origin_require(snap->'before'->>'reservation_digest'=r.digest
    AND snap->'before'->'versions'=versions AND snap->'before'->'origin_remaining'=origins,
    'Native origin pre-command versions or slices differ from proved history');
  IF p_kind='remainder' THEN
    SELECT coalesce(jsonb_agg(jsonb_build_object('id',id,'digest',digest) ORDER BY id),'[]'::jsonb) INTO expected
      FROM wms.physical_shipment_act WHERE document_id=p_document;
    PERFORM wms.native_origin_require(jsonb_array_length(expected)>0 AND snap->'acts'=expected,
      'Native origin remainder shipment anchors changed');
  ELSIF p_kind='full' THEN
    PERFORM wms.native_origin_require(NOT EXISTS(SELECT 1 FROM wms.physical_shipment_act WHERE document_id=p_document),
      'Full reservation cancellation cannot follow physical issue');
  END IF;
END $$;

CREATE FUNCTION wms.native_origin_validate_package(p_kind text, p_id integer) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE p record; r wms.invoice_reservation; snap jsonb; cmd jsonb; data jsonb; expected jsonb;
  line record; a jsonb; saved jsonb; base jsonb; result_lines jsonb:='[]'; requested jsonb;
  b wms.reservation_version; v wms.reservation_version; m wms.stock_movement; native boolean;
BEGIN
  SELECT * INTO p FROM (
    SELECT 'shipment'::text kind,id,organization_id,document_id,source_key,request_hash,digest,snapshot::jsonb snapshot,actor
      FROM wms.physical_shipment_act
    UNION ALL SELECT 'full',id,organization_id,document_id,source_key,request_hash,digest,snapshot::jsonb,actor
      FROM wms.invoice_reservation_release
    UNION ALL SELECT 'remainder',id,organization_id,document_id,source_key,request_hash,digest,snapshot::jsonb,actor
      FROM wms.invoice_remainder_release
  ) packages WHERE kind=p_kind AND id=p_id;
  PERFORM wms.native_origin_require(p.id IS NOT NULL,'Native origin package is missing');
  SELECT * INTO r FROM wms.invoice_reservation WHERE document_id=p.document_id;
  native:=wms.native_origin_validate_reservation(p.document_id);
  snap:=p.snapshot;
  IF NOT native THEN
    PERFORM wms.native_origin_require(NOT snap ?| ARRAY['origin_policy','command_digest','command']
      AND NOT EXISTS(SELECT 1 FROM jsonb_array_elements(snap->'lines') e WHERE e ?| ARRAY['origin_slices','warehouse_id']),
      'Legacy package cannot carry native origin fields');
    RETURN;
  END IF;
  cmd:=snap->'command'; data:=cmd->'data';
  PERFORM wms.native_origin_require(p.organization_id=r.organization_id
    AND snap->'organization_id'=to_jsonb(p.organization_id) AND snap->'document_id'=to_jsonb(p.document_id)
    AND snap->>'reservation_digest'=r.digest AND snap->>'actor'=p.actor
    AND snap->'origin_policy'=r.snapshot::jsonb->'origin_policy'
    AND p.digest=accounting.financial_sha(snap) AND p.request_hash=accounting.financial_sha(cmd)
    AND snap->>'command_digest'=p.request_hash AND jsonb_typeof(data)='object'
    AND data->>'source_key'=p.source_key AND data->'evidence'=snap->'evidence'
    AND jsonb_typeof(snap->'lines')='array' AND jsonb_array_length(snap->'lines')>0,
    'Native origin package identity, full digest or command digest changed');
  expected:=jsonb_build_object('organization_id',r.organization_id,'document_id',r.document_id,
    CASE WHEN p_kind='full' THEN 'version' ELSE 'document_version' END,r.snapshot::jsonb->'version',
    'content_sha256',r.snapshot::jsonb->'content_sha256','origin_policy',r.snapshot::jsonb->'origin_policy','data',data);
  IF p_kind='shipment' THEN expected:=expected||jsonb_build_object('execution_mode',snap->'execution_mode'); END IF;
  PERFORM wms.native_origin_require(cmd=expected,'Native origin command scope changed');
  IF p_kind='full' THEN
    PERFORM wms.native_origin_require(wms.native_origin_keys(data,ARRAY['source_key','expected_reservation_digest',
      'expected_remaining_digest','fulfillment_review_id','fulfillment_review_digest','evidence'])
      AND data->>'expected_reservation_digest'=r.digest
      AND data->>'expected_remaining_digest'=accounting.financial_sha(snap->'before')
      AND snap->'document_version'=r.snapshot::jsonb->'version'
      AND snap->'content_sha256'=r.snapshot::jsonb->'content_sha256',
      'Native full cancellation command is inconsistent');
  ELSE
    PERFORM wms.native_origin_require(data->'expected_version'=r.snapshot::jsonb->'version'
      AND data->'expected_content_sha256'=r.snapshot::jsonb->'content_sha256'
      AND snap->>'source_key'=p.source_key AND snap->>'request_hash'=p.request_hash,
      'Native origin child command identity changed');
    IF p_kind='shipment' THEN
      PERFORM wms.native_origin_require(wms.native_origin_keys(data,ARRAY['source_key','expected_version',
        'expected_content_sha256','expected_reservation_digest','expected_remaining_digest','expected_physical_digest',
        'operation_date','evidence','lines']) AND data->>'expected_reservation_digest'=r.digest
        AND data->>'expected_remaining_digest'=accounting.financial_sha(snap->'before')
        AND data->>'expected_physical_digest'=accounting.financial_sha(snap->'physical')
        AND data->'operation_date'=snap->'operation_date'
        AND snap->'document_version'=r.snapshot::jsonb->'version'
        AND snap->'content_sha256'=r.snapshot::jsonb->'content_sha256'
        AND snap->>'kind'='internal_physical_shipment' AND snap->>'execution_mode' IN ('wms','document')
        AND jsonb_typeof(data->'lines')='array',
        'Native shipment command is inconsistent');
      PERFORM wms.native_origin_require(EXISTS(SELECT 1 FROM wms.physical_shipment_act x WHERE x.id=p_id
        AND x.document_version=(snap->>'document_version')::integer AND x.content_sha256=snap->>'content_sha256'
        AND x.reservation_digest=r.digest AND x.operation_date::text=snap->>'operation_date'),
        'Native shipment typed header differs from snapshot');
    ELSE
      PERFORM wms.native_origin_require(wms.native_origin_keys(data,ARRAY['source_key','expected_version',
        'expected_content_sha256','expected_basis_digest','evidence'])
        AND data->>'expected_basis_digest'=accounting.financial_sha(jsonb_build_object('before',snap->'before','acts',snap->'acts')),
        'Native remainder command is inconsistent');
    END IF;
  END IF;
  PERFORM wms.native_origin_validate_before(r.document_id,p_kind,p_id,snap);
  FOR line IN SELECT * FROM (
    SELECT 'shipment'::text kind,l.id,l.source,l.line_no,l.before_id,l.after_id,l.qty,l.movement_id,l.sku_code,l.warehouse
      FROM wms.physical_shipment_line l WHERE p_kind='shipment' AND l.act_id=p_id
    UNION ALL SELECT 'full',l.id,l.source,l.line_no,l.before_id,l.after_id,l.released_qty,NULL,NULL,NULL
      FROM wms.invoice_reservation_release_line l WHERE p_kind='full' AND l.release_id=p_id
    UNION ALL SELECT 'remainder',l.id,l.source,l.line_no,l.before_id,l.after_id,l.qty,NULL,NULL,NULL
      FROM wms.invoice_remainder_release_line l WHERE p_kind='remainder' AND l.release_id=p_id
    ) linked_lines ORDER BY source COLLATE "C"
  LOOP
    SELECT value INTO a FROM jsonb_array_elements(r.snapshot::jsonb->'allocations') WHERE value->>'source'=line.source;
    SELECT value INTO saved FROM jsonb_array_elements(snap->'lines') WHERE value->>'source'=line.source;
    SELECT * INTO b FROM wms.reservation_version WHERE id=line.before_id;
    SELECT * INTO v FROM wms.reservation_version WHERE id=line.after_id;
    PERFORM wms.native_origin_require(a IS NOT NULL AND saved IS NOT NULL AND b.id IS NOT NULL AND v.id IS NOT NULL
      AND line.line_no=(a->>'line_no')::integer AND b.organization_id=r.organization_id AND v.organization_id=r.organization_id
      AND b.source=line.source AND v.source=line.source AND b.sku_code=a->>'sku_code' AND v.sku_code=b.sku_code
      AND b.warehouse=a->>'warehouse' AND v.warehouse=b.warehouse
      AND line.qty>0 AND line.qty<1000000000000 AND v.version=b.version+1 AND b.qty-line.qty=v.qty AND v.qty>=0,
      'Native package line crosses reservation scope or quantity chain');
    IF p_kind='shipment' THEN
      SELECT * INTO m FROM wms.stock_movement WHERE id=line.movement_id;
      PERFORM wms.native_origin_require(m.id IS NOT NULL AND m.organization_id=r.organization_id
        AND m.warehouse=b.warehouse AND m.sku_code=b.sku_code AND line.warehouse=b.warehouse AND line.sku_code=b.sku_code
        AND m.kind='out' AND m.reason='shipment' AND m.qty=line.qty AND m.receipt_line_id IS NULL
        AND m.doc_ref='physical-act:'||p_id::text
        AND snap->>'execution_mode'=CASE WHEN (r.execution_modes::jsonb->>b.warehouse)::boolean THEN 'wms' ELSE 'document' END,
        'Native shipment movement or execution mode differs from package');
      base:=jsonb_build_object('source',line.source,'line_no',line.line_no,'sku_code',b.sku_code,'warehouse',b.warehouse,
        'qty',line.qty::numeric(14,2)::text,'before_id',b.id,'after_id',v.id,'movement_id',m.id);
    ELSIF p_kind='full' THEN
      PERFORM wms.native_origin_require(b.version=1 AND v.version=2 AND v.qty=0,'Native full cancellation must release initial reservation');
      base:=jsonb_build_object('source',line.source,'line_no',line.line_no,'sku_code',b.sku_code,'warehouse',b.warehouse,
        'before_id',b.id,'before_version',b.version,'before_qty',b.qty::numeric(14,2)::text,
        'after_id',v.id,'after_version',v.version,'after_qty','0.00','released_qty',line.qty::numeric(14,2)::text);
    ELSE
      PERFORM wms.native_origin_require(v.qty=0,'Native remainder must release every selected remainder');
      base:=jsonb_build_object('source',line.source,'line_no',line.line_no,'qty',line.qty::numeric(14,2)::text,
        'before_id',b.id,'after_id',v.id);
    END IF;
    IF a ? 'origin_slices' THEN
      PERFORM wms.native_origin_require(saved->'warehouse_id'=a->'warehouse_id','Native package warehouse ID changed');
      PERFORM wms.native_origin_validate_slices(saved->'origin_slices',line.qty,r.organization_id,
        (a->>'warehouse_id')::integer,a->>'warehouse',a->>'sku_code');
      base:=base||jsonb_build_object('warehouse_id',a->'warehouse_id','origin_slices',saved->'origin_slices');
    END IF;
    PERFORM wms.native_origin_require(saved=base,'Native package line snapshot differs from its typed links');
    PERFORM wms.native_origin_require(EXISTS(SELECT 1 FROM jsonb_array_elements(snap->'before'->'versions') e
      WHERE e->>'source'=line.source AND e->'id'=to_jsonb(b.id)), 'Native package consumed a stale reservation version');
    IF p_kind='shipment' THEN
      requested:=jsonb_build_object('line_no',line.line_no,'warehouse',b.warehouse,'qty',line.qty::numeric(14,2)::text);
      IF a ? 'origin_slices' THEN requested:=requested||jsonb_build_object('origin_slices',saved->'origin_slices'); END IF;
      PERFORM wms.native_origin_require((SELECT count(*) FROM jsonb_array_elements(data->'lines') e WHERE e=requested)=1,
        'Native shipment command line differs from package');
    ELSIF a ? 'origin_slices' THEN
      PERFORM wms.native_origin_require(EXISTS(SELECT 1 FROM jsonb_array_elements(snap->'before'->'origin_remaining') e
        WHERE e->>'source'=line.source AND e->'slices'=saved->'origin_slices'),
        'Native cancellation did not release exactly the remaining origin slices');
    END IF;
    result_lines:=result_lines||jsonb_build_array(base);
  END LOOP;
  PERFORM wms.native_origin_require(snap->'lines'=result_lines AND jsonb_array_length(result_lines)>0,
    'Native package has missing, duplicate, reordered or extra lines');
  IF p_kind='shipment' THEN
    PERFORM wms.native_origin_require(jsonb_array_length(data->'lines')=jsonb_array_length(result_lines),
      'Native shipment command contains extra lines');
  ELSE
    PERFORM wms.native_origin_require((SELECT count(*) FROM jsonb_array_elements(snap->'before'->'versions') e
      WHERE (e->>'qty')::numeric>0)=jsonb_array_length(result_lines),
      'Native cancellation omitted a positive remainder');
  END IF;
END $$;


CREATE FUNCTION wms.native_origin_events(p_document integer)
RETURNS TABLE(kind text, package_id integer, source text, before_id integer, after_id integer, qty numeric, slices jsonb)
LANGUAGE sql VOLATILE AS $$
  SELECT 'shipment'::text,p.id,l.source::text,l.before_id,l.after_id,l.qty,e->'origin_slices'
    FROM wms.physical_shipment_act p JOIN wms.physical_shipment_line l ON l.act_id=p.id,
    LATERAL jsonb_array_elements(p.snapshot::jsonb->'lines') e
    WHERE p.document_id=p_document AND e->>'source'=l.source
  UNION ALL SELECT 'full',p.id,l.source::text,l.before_id,l.after_id,l.released_qty,e->'origin_slices'
    FROM wms.invoice_reservation_release p JOIN wms.invoice_reservation_release_line l ON l.release_id=p.id,
    LATERAL jsonb_array_elements(p.snapshot::jsonb->'lines') e
    WHERE p.document_id=p_document AND e->>'source'=l.source
  UNION ALL SELECT 'remainder',p.id,l.source::text,l.before_id,l.after_id,l.qty,e->'origin_slices'
    FROM wms.invoice_remainder_release p JOIN wms.invoice_remainder_release_line l ON l.release_id=p.id,
    LATERAL jsonb_array_elements(p.snapshot::jsonb->'lines') e
    WHERE p.document_id=p_document AND e->>'source'=l.source
$$;

CREATE FUNCTION wms.native_origin_validate_document(p_document integer) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE r wms.invoice_reservation; native boolean; package record; a jsonb; v wms.reservation_version;
  event_row record; n integer; last_id integer; last_qty numeric; remaining jsonb; total numeric;
BEGIN
  native:=wms.native_origin_validate_reservation(p_document);
  SELECT * INTO STRICT r FROM wms.invoice_reservation WHERE document_id=p_document;
  FOR package IN
    SELECT 'shipment'::text kind,id FROM wms.physical_shipment_act WHERE document_id=p_document
    UNION ALL SELECT 'full',id FROM wms.invoice_reservation_release WHERE document_id=p_document
    UNION ALL SELECT 'remainder',id FROM wms.invoice_remainder_release WHERE document_id=p_document
  LOOP PERFORM wms.native_origin_validate_package(package.kind,package.id); END LOOP;
  IF NOT native THEN RETURN; END IF;
  FOR a IN SELECT value FROM jsonb_array_elements(r.snapshot::jsonb->'allocations') LOOP
    n:=0; last_id:=NULL; last_qty:=NULL; remaining:=a->'origin_slices';
    -- Deliberately include foreign-org rows with the same source: they cannot be
    -- silently discarded from the chain whose source belongs to this document.
    FOR v IN SELECT * FROM wms.reservation_version WHERE source=a->>'source' ORDER BY version,id LOOP
      n:=n+1;
      PERFORM wms.native_origin_require(v.organization_id=r.organization_id AND v.version=n
        AND v.sku_code=a->>'sku_code' AND v.warehouse=a->>'warehouse' AND v.qty>=0,
        'Native reservation version chain is incomplete or crosses scope');
      IF n=1 THEN
        PERFORM wms.native_origin_require(v.qty=(a->>'qty')::numeric AND v.evidence=r.snapshot->>'evidence'
          AND v.actor=r.actor AND NOT EXISTS(SELECT 1 FROM wms.native_origin_events(p_document) e WHERE e.after_id=v.id),
          'Native reservation initial version differs from allocation');
      ELSE
        SELECT * INTO event_row FROM wms.native_origin_events(p_document) e WHERE e.after_id=v.id;
        PERFORM wms.native_origin_require(event_row.after_id IS NOT NULL AND event_row.source=v.source
          AND event_row.before_id=last_id AND last_qty-event_row.qty=v.qty
          AND (SELECT count(*) FROM wms.native_origin_events(p_document) e WHERE e.after_id=v.id)=1
          AND (SELECT count(*) FROM (
            SELECT before_id,after_id FROM wms.physical_shipment_line
            UNION ALL SELECT before_id,after_id FROM wms.invoice_reservation_release_line
            UNION ALL SELECT before_id,after_id FROM wms.invoice_remainder_release_line
          ) e WHERE e.after_id=v.id)=1
          AND (SELECT count(*) FROM (
            SELECT before_id FROM wms.physical_shipment_line
            UNION ALL SELECT before_id FROM wms.invoice_reservation_release_line
            UNION ALL SELECT before_id FROM wms.invoice_remainder_release_line
          ) e WHERE e.before_id=last_id)=1,
          'Native version reduction requires one unique linked package');
        IF a ? 'origin_slices' THEN
          remaining:=wms.native_origin_subtract_slices(remaining,event_row.slices);
        END IF;
      END IF;
      IF a ? 'origin_slices' THEN
        SELECT coalesce(sum((e->>'qty')::numeric),0) INTO total FROM jsonb_array_elements(remaining) e;
        PERFORM wms.native_origin_require(total=v.qty,'Native remaining slices differ from reservation quantity');
      END IF;
      last_id:=v.id; last_qty:=v.qty;
    END LOOP;
    PERFORM wms.native_origin_require(n>0 AND (SELECT count(*) FROM wms.native_origin_events(p_document) e
      WHERE e.source=a->>'source')=n-1,'Native allocation or package has missing version history');
  END LOOP;
END $$;

CREATE FUNCTION wms.native_origin_validate_scope(p_org integer, p_name text, p_sku text) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE m wms.stock_movement; document integer; accepted numeric; allocated numeric; issued numeric; released numeric;
BEGIN
  PERFORM wms.native_origin_lock_name(p_name);
  PERFORM wms.native_origin_require(EXISTS(SELECT 1 FROM wms.warehouse_directory
    WHERE organization_id=p_org AND name=p_name AND origin_tracking_required),'Native origin scope policy is unavailable');
  PERFORM wms.native_origin_require(NOT EXISTS(SELECT 1 FROM wms.stock_movement
    WHERE warehouse=p_name AND sku_code=p_sku AND organization_id IS NULL),'Native origin history contains unowned movements');
  PERFORM wms.native_origin_require(NOT EXISTS(
    SELECT 1 FROM wms.reservation_version v WHERE v.organization_id=p_org AND v.warehouse=p_name AND v.sku_code=p_sku
    AND NOT EXISTS(SELECT 1 FROM wms.invoice_reservation r,
      LATERAL jsonb_array_elements(r.snapshot::jsonb->'allocations') a
      WHERE r.organization_id=p_org AND a->>'source'=v.source AND a->>'warehouse'=v.warehouse AND a->>'sku_code'=v.sku_code)),
    'Native origin history contains an orphan reservation, even if its latest quantity is zero');
  FOR document IN SELECT DISTINCT r.document_id FROM wms.invoice_reservation r,
    LATERAL jsonb_array_elements(r.snapshot::jsonb->'allocations') a
    WHERE r.organization_id=p_org AND a->>'warehouse'=p_name AND a->>'sku_code'=p_sku
  LOOP
    PERFORM wms.native_origin_require(wms.native_origin_validate_reservation(document),
      'Native origin history contains an unproved legacy reservation');
    PERFORM wms.native_origin_validate_document(document);
  END LOOP;
  FOR m IN SELECT * FROM wms.stock_movement WHERE organization_id=p_org AND warehouse=p_name AND sku_code=p_sku ORDER BY id LOOP
    IF m.kind='in' THEN PERFORM wms.native_origin_validate_receipt_movement(m.id);
    ELSIF m.kind='out' THEN
      PERFORM wms.native_origin_require(m.reason='shipment' AND EXISTS(
        SELECT 1 FROM wms.physical_shipment_line l JOIN wms.physical_shipment_act p ON p.id=l.act_id
          JOIN wms.invoice_reservation r ON r.document_id=p.document_id
        WHERE l.movement_id=m.id AND p.organization_id=p_org AND r.organization_id=p_org
          AND r.snapshot::jsonb ? 'origin_policy' AND m.doc_ref='physical-act:'||p.id::text
          AND l.warehouse=m.warehouse AND l.sku_code=m.sku_code AND l.qty=m.qty),
        'Native origin outgoing movement has no proved physical package');
    ELSE
      PERFORM wms.native_origin_require(false,'Unsupported native origin movement history');
    END IF;
  END LOOP;
  -- The complete scope has now been proved. Empty SUMs below mean no history,
  -- not an inference that unknown movements/reservations are zero.
  FOR m IN SELECT * FROM wms.stock_movement WHERE organization_id=p_org AND warehouse=p_name AND sku_code=p_sku AND kind='in' LOOP
    accepted:=m.qty;
    SELECT coalesce(sum((s->>'qty')::numeric),0) INTO allocated
      FROM wms.invoice_reservation r,LATERAL jsonb_array_elements(r.snapshot::jsonb->'allocations') a,
      LATERAL jsonb_array_elements(a->'origin_slices') s
      WHERE r.organization_id=p_org AND a->>'warehouse'=p_name AND a->>'sku_code'=p_sku
        AND s->'source_movement_id'=to_jsonb(m.id);
    SELECT coalesce(sum((s->>'qty')::numeric),0) INTO issued
      FROM wms.physical_shipment_act p,LATERAL jsonb_array_elements(p.snapshot::jsonb->'lines') l,
      LATERAL jsonb_array_elements(l->'origin_slices') s
      WHERE p.organization_id=p_org AND s->'source_movement_id'=to_jsonb(m.id);
    SELECT coalesce(sum((s->>'qty')::numeric),0) INTO released FROM (
      SELECT organization_id,snapshot::jsonb snap FROM wms.invoice_reservation_release
      UNION ALL SELECT organization_id,snapshot::jsonb FROM wms.invoice_remainder_release
    ) p,LATERAL jsonb_array_elements(p.snap->'lines') l,LATERAL jsonb_array_elements(l->'origin_slices') s
      WHERE p.organization_id=p_org AND s->'source_movement_id'=to_jsonb(m.id);
    PERFORM wms.native_origin_require(allocated-issued-released>=0
      AND accepted >= (allocated-issued-released)+issued,
      'Native origin accepted quantity is over-reserved or over-issued');
  END LOOP;
END $$;

CREATE FUNCTION wms.native_origin_guard_stock_movement() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE strict_old boolean:=false; strict_new boolean:=false;
BEGIN
  IF TG_OP='INSERT' THEN PERFORM wms.native_origin_lock_names(NULL,NEW.warehouse);
  ELSIF TG_OP='DELETE' THEN PERFORM wms.native_origin_lock_names(OLD.warehouse,NULL);
  ELSE PERFORM wms.native_origin_lock_names(OLD.warehouse,NEW.warehouse); END IF;
  IF TG_OP<>'INSERT' THEN
    SELECT EXISTS(SELECT 1 FROM wms.warehouse_directory WHERE origin_tracking_required AND name=OLD.warehouse
      AND (OLD.organization_id IS NULL OR organization_id=OLD.organization_id)) INTO strict_old;
  END IF;
  IF TG_OP='DELETE' THEN
    PERFORM wms.native_origin_require(NOT strict_old,'Strict origin stock history is immutable'); RETURN OLD;
  END IF;
  SELECT EXISTS(SELECT 1 FROM wms.warehouse_directory WHERE origin_tracking_required AND name=NEW.warehouse
    AND (NEW.organization_id IS NULL OR organization_id=NEW.organization_id)) INTO strict_new;
  IF strict_new THEN
    PERFORM wms.native_origin_require(NEW.organization_id>0,'Unowned stock cannot enter a strict warehouse name');
    PERFORM wms.native_origin_require(NEW.qty>0 AND NEW.qty<1000000000000 AND (
      (NEW.kind='in' AND NEW.reason='receipt' AND NEW.receipt_line_id IS NOT NULL)
      OR (NEW.kind='out' AND NEW.reason='shipment' AND NEW.receipt_line_id IS NULL
        AND (NEW.doc_ref LIKE 'native-origin-pending:%' OR NEW.doc_ref ~ '^physical-act:[1-9][0-9]*$'))),
      'Strict origin movement requires procurement receipt or linked physical shipment');
  END IF;
  IF TG_OP='UPDATE' AND (strict_old OR strict_new) THEN
    PERFORM wms.native_origin_require(strict_old AND strict_new AND NEW.kind='out'
      AND to_jsonb(OLD)-'doc_ref' IS NOT DISTINCT FROM to_jsonb(NEW)-'doc_ref'
      AND OLD.doc_ref LIKE 'native-origin-pending:%' AND NEW.doc_ref ~ '^physical-act:[1-9][0-9]*$',
      'Strict origin stock is immutable except for initial package binding');
  END IF;
  RETURN NEW;
END $$;

CREATE FUNCTION wms.native_origin_guard_participant() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE document integer; snap jsonb;
BEGIN
  IF TG_TABLE_NAME='invoice_reservation' THEN
    PERFORM wms.native_origin_lock_snapshot(NEW.snapshot::jsonb);
  ELSIF TG_TABLE_NAME='reservation_version' THEN
    PERFORM wms.native_origin_lock_name(NEW.warehouse);
    IF EXISTS(SELECT 1 FROM wms.warehouse_directory WHERE organization_id=NEW.organization_id
      AND name=NEW.warehouse AND origin_tracking_required) THEN
      PERFORM wms.native_origin_require(NEW.source ~ '^invoice:[1-9][0-9]*:[1-9][0-9]*:[0-9a-f]{32}$',
        'Strict origin reservations require an addressed invoice allocation');
    END IF;
  ELSE
    IF TG_TABLE_NAME IN ('physical_shipment_act','invoice_reservation_release','invoice_remainder_release') THEN
      document:=NEW.document_id;
    ELSIF TG_TABLE_NAME='physical_shipment_line' THEN
      SELECT document_id INTO document FROM wms.physical_shipment_act WHERE id=NEW.act_id;
    ELSIF TG_TABLE_NAME='invoice_reservation_release_line' THEN
      SELECT document_id INTO document FROM wms.invoice_reservation_release WHERE id=NEW.release_id;
    ELSE
      SELECT document_id INTO document FROM wms.invoice_remainder_release WHERE id=NEW.release_id;
    END IF;
    SELECT snapshot::jsonb INTO snap FROM wms.invoice_reservation WHERE document_id=document;
    PERFORM wms.native_origin_lock_snapshot(snap);
  END IF;
  RETURN NEW;
END $$;

CREATE FUNCTION wms.native_origin_validate_participant() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE document integer; scope record; snap jsonb; m wms.stock_movement; strict_now boolean; native_package boolean;
BEGIN
  IF TG_TABLE_NAME='stock_movement' THEN
    SELECT * INTO m FROM wms.stock_movement WHERE id=NEW.id;
    IF m.id IS NULL THEN RETURN NEW; END IF;
    PERFORM wms.native_origin_lock_name(m.warehouse);
    SELECT EXISTS(SELECT 1 FROM wms.warehouse_directory WHERE organization_id=m.organization_id
      AND name=m.warehouse AND origin_tracking_required) INTO strict_now;
    SELECT p.document_id,r.snapshot::jsonb ? 'origin_policy' INTO document,native_package
      FROM wms.physical_shipment_line l JOIN wms.physical_shipment_act p ON p.id=l.act_id
        JOIN wms.invoice_reservation r ON r.document_id=p.document_id WHERE l.movement_id=m.id;
    IF m.doc_ref LIKE 'native-origin-pending:%' OR (strict_now AND m.kind='out') THEN
      PERFORM wms.native_origin_require(document IS NOT NULL AND native_package
        AND m.doc_ref ~ '^physical-act:[1-9][0-9]*$', 'Native outgoing movement lacks a completed immutable package');
    END IF;
    IF strict_now THEN PERFORM wms.native_origin_validate_scope(m.organization_id,m.warehouse,m.sku_code); END IF;
    IF native_package THEN PERFORM wms.native_origin_validate_document(document); END IF;
    RETURN NEW;
  ELSIF TG_TABLE_NAME='reservation_version' THEN
    IF NEW.source LIKE 'invoice:%' THEN
      PERFORM wms.native_origin_require(NEW.source ~ '^invoice:[1-9][0-9]*:[1-9][0-9]*:[0-9a-f]{32}$',
        'Invalid invoice reservation namespace');
      document:=split_part(NEW.source,':',2)::integer;
    ELSE RETURN NEW; END IF;
  ELSIF TG_TABLE_NAME IN ('invoice_reservation','physical_shipment_act','invoice_reservation_release','invoice_remainder_release') THEN
    document:=NEW.document_id;
  ELSIF TG_TABLE_NAME='physical_shipment_line' THEN
    SELECT document_id INTO document FROM wms.physical_shipment_act WHERE id=NEW.act_id;
  ELSIF TG_TABLE_NAME='invoice_reservation_release_line' THEN
    SELECT document_id INTO document FROM wms.invoice_reservation_release WHERE id=NEW.release_id;
  ELSE
    SELECT document_id INTO document FROM wms.invoice_remainder_release WHERE id=NEW.release_id;
  END IF;
  PERFORM wms.native_origin_validate_document(document);
  SELECT snapshot::jsonb INTO snap FROM wms.invoice_reservation WHERE document_id=document;
  FOR scope IN SELECT DISTINCT a->>'warehouse' place,a->>'sku_code' sku,r.organization_id org
    FROM wms.invoice_reservation r,LATERAL jsonb_array_elements(r.snapshot::jsonb->'allocations') a
    JOIN wms.warehouse_directory d ON d.name=a->>'warehouse'
    WHERE r.document_id=document AND d.organization_id=r.organization_id AND d.origin_tracking_required
  LOOP PERFORM wms.native_origin_validate_scope(scope.org,scope.place,scope.sku); END LOOP;
  RETURN NEW;
END $$;

CREATE FUNCTION wms.native_origin_guard_truncate() RETURNS trigger
LANGUAGE plpgsql AS $$ BEGIN
  IF current_setting('transaction_isolation')<>'read committed' THEN
    RAISE EXCEPTION 'Native origin truncate requires READ COMMITTED' USING ERRCODE='25001';
  END IF;
  -- TRUNCATE already owns ACCESS EXCLUSIVE on its target. Activation and
  -- participating DML cannot race past that table lock and the fresh reads.
  PERFORM wms.native_origin_require(NOT EXISTS(SELECT 1 FROM wms.warehouse_directory WHERE origin_tracking_required)
    AND NOT EXISTS(SELECT 1 FROM wms.invoice_reservation WHERE snapshot::jsonb ? 'origin_policy'),
    'Native origin policy and history cannot be truncated');
  RETURN NULL;
END $$;


CREATE TRIGGER native_origin_warehouse_guard BEFORE INSERT OR UPDATE OR DELETE ON wms.warehouse_directory
FOR EACH ROW EXECUTE FUNCTION wms.native_origin_guard_warehouse();
CREATE TRIGGER native_origin_receipt_guard BEFORE INSERT OR UPDATE OR DELETE ON wms.receipt
FOR EACH ROW EXECUTE FUNCTION wms.native_origin_guard_receipt();
CREATE TRIGGER native_origin_stock_movement_guard BEFORE INSERT OR UPDATE OR DELETE ON wms.stock_movement
FOR EACH ROW EXECUTE FUNCTION wms.native_origin_guard_stock_movement();
CREATE CONSTRAINT TRIGGER native_origin_stock_movement_complete AFTER INSERT OR UPDATE ON wms.stock_movement
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION wms.native_origin_validate_participant();

CREATE TRIGGER native_origin_invoice_reservation_lock BEFORE INSERT ON wms.invoice_reservation
FOR EACH ROW EXECUTE FUNCTION wms.native_origin_guard_participant();
CREATE CONSTRAINT TRIGGER native_origin_invoice_reservation_complete AFTER INSERT ON wms.invoice_reservation
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION wms.native_origin_validate_participant();

CREATE TRIGGER native_origin_reservation_version_lock BEFORE INSERT ON wms.reservation_version
FOR EACH ROW EXECUTE FUNCTION wms.native_origin_guard_participant();
CREATE CONSTRAINT TRIGGER native_origin_reservation_version_complete AFTER INSERT ON wms.reservation_version
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION wms.native_origin_validate_participant();

CREATE TRIGGER native_origin_physical_shipment_act_lock BEFORE INSERT ON wms.physical_shipment_act
FOR EACH ROW EXECUTE FUNCTION wms.native_origin_guard_participant();
CREATE CONSTRAINT TRIGGER native_origin_physical_shipment_act_complete AFTER INSERT ON wms.physical_shipment_act
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION wms.native_origin_validate_participant();

CREATE TRIGGER native_origin_physical_shipment_line_lock BEFORE INSERT ON wms.physical_shipment_line
FOR EACH ROW EXECUTE FUNCTION wms.native_origin_guard_participant();
CREATE CONSTRAINT TRIGGER native_origin_physical_shipment_line_complete AFTER INSERT ON wms.physical_shipment_line
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION wms.native_origin_validate_participant();

CREATE TRIGGER native_origin_invoice_reservation_release_lock BEFORE INSERT ON wms.invoice_reservation_release
FOR EACH ROW EXECUTE FUNCTION wms.native_origin_guard_participant();
CREATE CONSTRAINT TRIGGER native_origin_invoice_reservation_release_complete AFTER INSERT ON wms.invoice_reservation_release
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION wms.native_origin_validate_participant();

CREATE TRIGGER native_origin_invoice_reservation_release_line_lock BEFORE INSERT ON wms.invoice_reservation_release_line
FOR EACH ROW EXECUTE FUNCTION wms.native_origin_guard_participant();
CREATE CONSTRAINT TRIGGER native_origin_invoice_reservation_release_line_complete AFTER INSERT ON wms.invoice_reservation_release_line
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION wms.native_origin_validate_participant();

CREATE TRIGGER native_origin_invoice_remainder_release_lock BEFORE INSERT ON wms.invoice_remainder_release
FOR EACH ROW EXECUTE FUNCTION wms.native_origin_guard_participant();
CREATE CONSTRAINT TRIGGER native_origin_invoice_remainder_release_complete AFTER INSERT ON wms.invoice_remainder_release
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION wms.native_origin_validate_participant();

CREATE TRIGGER native_origin_invoice_remainder_release_line_lock BEFORE INSERT ON wms.invoice_remainder_release_line
FOR EACH ROW EXECUTE FUNCTION wms.native_origin_guard_participant();
CREATE CONSTRAINT TRIGGER native_origin_invoice_remainder_release_line_complete AFTER INSERT ON wms.invoice_remainder_release_line
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION wms.native_origin_validate_participant();

CREATE TRIGGER native_origin_warehouse_directory_truncate BEFORE TRUNCATE ON wms.warehouse_directory
FOR EACH STATEMENT EXECUTE FUNCTION wms.native_origin_guard_truncate();

CREATE TRIGGER native_origin_stock_movement_truncate BEFORE TRUNCATE ON wms.stock_movement
FOR EACH STATEMENT EXECUTE FUNCTION wms.native_origin_guard_truncate();

CREATE TRIGGER native_origin_receipt_truncate BEFORE TRUNCATE ON wms.receipt
FOR EACH STATEMENT EXECUTE FUNCTION wms.native_origin_guard_truncate();

CREATE TRIGGER native_origin_receipt_line_truncate BEFORE TRUNCATE ON wms.receipt_line
FOR EACH STATEMENT EXECUTE FUNCTION wms.native_origin_guard_truncate();

CREATE TRIGGER native_origin_primary_receipt_binding_truncate BEFORE TRUNCATE ON wms.primary_receipt_binding
FOR EACH STATEMENT EXECUTE FUNCTION wms.native_origin_guard_truncate();

CREATE TRIGGER native_origin_invoice_reservation_truncate BEFORE TRUNCATE ON wms.invoice_reservation
FOR EACH STATEMENT EXECUTE FUNCTION wms.native_origin_guard_truncate();

CREATE TRIGGER native_origin_reservation_version_truncate BEFORE TRUNCATE ON wms.reservation_version
FOR EACH STATEMENT EXECUTE FUNCTION wms.native_origin_guard_truncate();

CREATE TRIGGER native_origin_physical_shipment_act_truncate BEFORE TRUNCATE ON wms.physical_shipment_act
FOR EACH STATEMENT EXECUTE FUNCTION wms.native_origin_guard_truncate();

CREATE TRIGGER native_origin_physical_shipment_line_truncate BEFORE TRUNCATE ON wms.physical_shipment_line
FOR EACH STATEMENT EXECUTE FUNCTION wms.native_origin_guard_truncate();

CREATE TRIGGER native_origin_invoice_reservation_release_truncate BEFORE TRUNCATE ON wms.invoice_reservation_release
FOR EACH STATEMENT EXECUTE FUNCTION wms.native_origin_guard_truncate();

CREATE TRIGGER native_origin_invoice_reservation_release_line_truncate BEFORE TRUNCATE ON wms.invoice_reservation_release_line
FOR EACH STATEMENT EXECUTE FUNCTION wms.native_origin_guard_truncate();

CREATE TRIGGER native_origin_invoice_remainder_release_truncate BEFORE TRUNCATE ON wms.invoice_remainder_release
FOR EACH STATEMENT EXECUTE FUNCTION wms.native_origin_guard_truncate();

CREATE TRIGGER native_origin_invoice_remainder_release_line_truncate BEFORE TRUNCATE ON wms.invoice_remainder_release_line
FOR EACH STATEMENT EXECUTE FUNCTION wms.native_origin_guard_truncate();
