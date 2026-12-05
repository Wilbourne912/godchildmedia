-- ============================================================================
-- 912 FRICTION PIPELINE: SAGIS STAGING & RESOLUTION HELPERS
-- Compatible with existing Supabase schema (properties, listing_properties,
-- public_records, listings)
-- ============================================================================

CREATE TABLE IF NOT EXISTS public.raw_sagis (
    pin                 text PRIMARY KEY,
    object_id           integer,
    prop_address_full   text,
    prop_address_num    text,
    prop_street_name    text,
    prop_street_type    text,
    prop_city           text,
    prop_zip            text,
    owner               text,
    owner2              text,
    mailing_address     text,
    mailing_city        text,
    mailing_state       text,
    mailing_zip         text,
    property_use        text,
    commercial_cat      text,
    land_use_1          text,
    acres               numeric,
    year_built          integer,
    effective_yb        integer,
    fair_market_value   bigint,
    fmv_land            bigint,
    fmv_building        bigint,
    total_assessment    bigint,
    sale_price          bigint,
    sale_date           date,
    sale_quality        text,
    sale_book           text,
    sale_page           text,
    legal_description   text,
    nbhd_code_boa       text,
    municipality        text,
    district_tad        text,
    district_ez         text,
    sagis_updated_at    timestamptz,
    payload_sha256      text NOT NULL,
    raw_attributes      jsonb NOT NULL,
    geometry_json       jsonb,
    first_seen_at       timestamptz NOT NULL DEFAULT now(),
    last_seen_at        timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS raw_sagis_addr_num_street_idx
    ON public.raw_sagis (prop_address_num, prop_street_name);

-- Ensure properties.parcel_id has a unique index for deterministic upserts
CREATE UNIQUE INDEX IF NOT EXISTS properties_parcel_id_unique_idx
    ON public.properties (parcel_id)
    WHERE parcel_id IS NOT NULL;

-- Ensure listing_properties supports idempotent linking
CREATE UNIQUE INDEX IF NOT EXISTS listing_properties_listing_property_uidx
    ON public.listing_properties (listing_id, property_id);

-- Friction view across linked Chatham listings, properties, and SAGIS records
CREATE OR REPLACE VIEW public.v_chatham_property_friction AS
SELECT
    l.id AS listing_id,
    l.slug,
    l.name AS business_name,
    l.status AS listing_status,
    l.publish_status,
    l.address AS listing_address,
    l.suite_or_unit,
    p.parcel_id AS pin,
    p.zoning_code,
    p.year_built,
    p.lot_acres,
    lp.relationship AS occupancy_relationship,
    rs.owner AS parcel_owner,
    rs.owner2 AS parcel_owner2,
    rs.mailing_address,
    rs.mailing_city,
    rs.mailing_state,
    rs.mailing_zip,
    rs.fair_market_value,
    rs.total_assessment,
    rs.sale_price AS last_sale_price,
    rs.sale_date AS last_sale_date,
    -- Deterministic friction flags
    (UPPER(COALESCE(rs.mailing_state, '')) <> '' AND UPPER(rs.mailing_state) <> 'GA') AS is_out_of_state_owner,
    (LEFT(COALESCE(rs.property_use, ''), 1) = 'R') AS is_residential_parcel,
    (rs.sale_date IS NOT NULL AND rs.sale_date >= (CURRENT_DATE - INTERVAL '24 months')) AS is_recent_deed_transfer,
    (
        COALESCE(l.status, '') IN ('closed', 'permanently_closed', 'temporarily_closed')
        AND LEFT(COALESCE(rs.property_use, ''), 1) = 'C'
    ) AS is_vacant_or_closed_commercial
FROM public.listings l
JOIN public.counties c ON c.id = l.county_id AND c.slug = 'chatham'
LEFT JOIN public.listing_properties lp ON lp.listing_id = l.id
LEFT JOIN public.properties p ON p.id = lp.property_id
LEFT JOIN public.raw_sagis rs ON rs.pin = p.parcel_id;

