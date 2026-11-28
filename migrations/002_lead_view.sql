-- Read model joining CRM rows with *unexpired* provider content.
CREATE VIEW lead_view AS
SELECT
  b.*,
  COALESCE(json_extract(c.payload, '$.name'), b.manual_name)       AS name,
  COALESCE(json_extract(c.payload, '$.phone'), b.manual_phone)     AS phone,
  CASE WHEN json_extract(c.payload, '$.phone') IS NOT NULL THEN 'google_places'
       WHEN b.manual_phone IS NOT NULL THEN 'manual' END           AS phone_source,
  json_extract(c.payload, '$.address')          AS address,
  json_extract(c.payload, '$.city')             AS city,
  json_extract(c.payload, '$.state')            AS state,
  json_extract(c.payload, '$.zip')              AS zip,
  json_extract(c.payload, '$.lat')              AS lat,
  json_extract(c.payload, '$.lng')              AS lng,
  json_extract(c.payload, '$.rating')           AS rating,
  json_extract(c.payload, '$.reviews')          AS reviews,
  json_extract(c.payload, '$.business_status')  AS business_status,
  json_extract(c.payload, '$.maps_url')         AS maps_url,
  json_extract(c.payload, '$.primary_type_label') AS google_type,
  c.fetched_at                                  AS provider_fetched_at,
  c.expires_at                                  AS provider_expires_at,
  u.name                                        AS assigned_name
FROM businesses b
LEFT JOIN provider_place_cache c ON c.business_id = b.id AND c.expires_at > datetime('now')
LEFT JOIN users u ON u.id = b.assigned_user_id;
