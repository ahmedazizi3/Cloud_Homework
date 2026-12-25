-- Demo data matching the assignment parameters:
--   assembly 1 has 36 sub-parts (K=3, S1=8, S2=4).

INSERT INTO parts (id, name, description, stock)
VALUES (1, 'Industrial Pressure Sensor', '4-20 mA pressure transmitter', 10)
ON CONFLICT (id) DO NOTHING;

INSERT INTO parts (id, name, description, stock)
SELECT
    i,
    'Spare Part ' || LPAD(i::text, 2, '0'),
    'Seeded demo component ' || LPAD(i::text, 2, '0'),
    50
FROM generate_series(2, 36) AS i
ON CONFLICT (id) DO NOTHING;

SELECT setval(
    pg_get_serial_sequence('parts', 'id'),
    COALESCE((SELECT MAX(id) FROM parts), 1)
);

INSERT INTO assemblies (id, name, description)
VALUES (
    1,
    'Industrial Control Assembly',
    'Demo assembly with 36 sub-parts (K=3, S1=8, S2=4)'
)
ON CONFLICT (id) DO NOTHING;

SELECT setval(
    pg_get_serial_sequence('assemblies', 'id'),
    COALESCE((SELECT MAX(id) FROM assemblies), 1)
);

INSERT INTO assembly_items (assembly_id, part_id, line_number, quantity)
SELECT
    1,
    p.id,
    ROW_NUMBER() OVER (ORDER BY p.id),
    1 + ((p.id - 1) % 3)
FROM parts p
WHERE p.id BETWEEN 1 AND 36
ORDER BY p.id
ON CONFLICT (assembly_id, line_number) DO NOTHING;
