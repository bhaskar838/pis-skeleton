-- What a corner shop's own software keeps (shop_database.py; the office of Phase 5's journey): surrogate keys, foreign
-- keys, bookkeeping times, money as numeric. Its statuses are the CBM's words: a table with one of its own
-- (``completed``) fails its dry run and waits for a person (ADR-0155).
CREATE TABLE customers (id bigserial PRIMARY KEY, full_name text NOT NULL, email text, phone text, city text,
  created_at timestamptz NOT NULL, updated_at timestamptz NOT NULL);
CREATE TABLE orders (id bigserial PRIMARY KEY, customer_id bigint NOT NULL REFERENCES customers, order_number text,
  ordered_at timestamptz NOT NULL, status text NOT NULL, total_amount numeric(12, 2), currency char(3),
  updated_at timestamptz NOT NULL);
CREATE TABLE order_items (order_id bigint REFERENCES orders, line_no smallint, sku text, product_name text,
  quantity integer, unit_price numeric(12, 2), line_total numeric(12, 2), PRIMARY KEY (order_id, line_no));
CREATE TABLE invoices (id bigserial PRIMARY KEY, invoice_number text NOT NULL, customer_id bigint, issued_on date,
  due_on date, status text, total_amount numeric(12, 2), tax_amount numeric(12, 2), currency char(3),
  updated_at timestamptz NOT NULL);
CREATE TABLE payments (id bigserial PRIMARY KEY, invoice_id bigint REFERENCES invoices, amount numeric(12, 2),
  currency char(3), method text, status text, paid_at timestamptz, reference text, updated_at timestamptz NOT NULL);
INSERT INTO customers (full_name, email, phone, city, created_at, updated_at)
  SELECT (ARRAY['Asha Rao', 'Ravi Kumar', 'Meera Iyer', 'John Dsouza', 'Priya Nair'])[g % 5 + 1] || ' ' || g,
    'c' || g || '@example.com', '98765' || lpad(g::text, 5, '0'), (ARRAY['Pune', 'Mumbai', 'Delhi'])[g % 3 + 1],
    timestamptz '2026-01-05 04:30:00+00' + g * interval '4 days', timestamptz '2026-01-05 04:30:00+00' + g * interval '4 days' FROM generate_series(1, 40) g;
INSERT INTO orders (customer_id, order_number, ordered_at, status, total_amount, currency, updated_at)
  SELECT g % 40 + 1, 'SO-' || 1000 + g, timestamptz '2026-01-05 04:30:00+00' + g * interval '4 days', (ARRAY['delivered', 'pending', 'cancelled'])[g % 3 + 1],
    g * 250.5, 'INR', timestamptz '2026-01-05 04:30:00+00' + g * interval '4 days' FROM generate_series(1, 60) g;
INSERT INTO order_items SELECT (g + 1) / 2, g % 2 + 1, 'SKU-' || g % 9, 'Item ' || g % 9, g % 5 + 1, 100 + g,
    (100 + g) * (g % 5 + 1) FROM generate_series(1, 120) g;
INSERT INTO invoices (invoice_number, customer_id, issued_on, due_on, status, total_amount, tax_amount, currency,
    updated_at)
  SELECT 'INV-' || lpad(g::text, 5, '0'), g % 40 + 1, date '2026-01-05' + g * 4, date '2026-01-20' + g * 4,
    (ARRAY['paid', 'issued'])[g % 2 + 1], g * 250.5, g * 25.05, 'INR', timestamptz '2026-01-05 04:30:00+00' + g * interval '4 days' FROM generate_series(1, 60) g;
INSERT INTO payments (invoice_id, amount, currency, method, status, paid_at, reference, updated_at)
  SELECT g, g * 250.5, 'INR', (ARRAY['upi', 'card', 'netbanking'])[g % 3 + 1],
    CASE WHEN g % 7 = 0 THEN 'failed' ELSE 'captured' END, timestamptz '2026-01-05 04:30:00+00' + g * interval '4 days', 'pay_' || lpad(to_hex(g), 8, '0'), timestamptz '2026-01-05 04:30:00+00' + g * interval '4 days'
  FROM generate_series(1, 60) g;
