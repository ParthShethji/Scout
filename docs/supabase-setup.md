# Supabase database setup

Supabase Free is the only configured database for this prototype. `DATABASE_URL` is mandatory; local database fallback support has been removed.

1. Create a dedicated Free project in your Supabase account. Use a nearby region.
2. Open **Connect**, select **Session pooler**, and copy the PostgreSQL URI (port 5432). Replace its password placeholder with your database password, URL-encoding special characters.
3. Copy `.env.example` to `.env` and set `DATABASE_URL` to that URI with `sslmode=require`. The `.env` file is ignored by Git. Do not put this URI in frontend code or share it in chat.
4. The backend connects to Postgres directly. No Supabase publishable/anon key or service-role key is needed for this architecture.
5. Schema setup enables `vector` and `ltree`. All marketplace tables belong in a private `marketplace` schema, outside the default public Data API. Only the backend exposes allowlisted fields; sealed quotes and private price bounds must not be available through Supabase's browser API.

The project, schema and seed are already created. The backend connection and release/refund demos have been verified against Supabase. The plugin manages the database; the backend connects using the URI in `.env`.

Tests and evaluation use disposable `marketplace_test_*` schemas on the configured Supabase database, with automatic cleanup. They require network access and schema-creation permissions, and do not reset the application schema.

References:
- https://supabase.com/docs/guides/database/connecting-to-postgres
- https://supabase.com/pricing
