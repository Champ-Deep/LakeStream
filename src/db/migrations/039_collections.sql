-- Datasets that people started on the Collect screen. The rows are in the data
-- layer, which knows this web app as one caller, so whose each one is stays here.
CREATE TABLE IF NOT EXISTS collections (
    dataset_id UUID PRIMARY KEY,
    user_id    UUID NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    org_id     UUID NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
    name       TEXT NOT NULL,
    task       TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_collections_user ON collections (user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_collections_created ON collections (created_at DESC);
