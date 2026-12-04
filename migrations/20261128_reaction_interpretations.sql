CREATE TABLE IF NOT EXISTS reaction_interpretations (
    post_id VARCHAR(100) PRIMARY KEY,
    mapping_json TEXT NOT NULL DEFAULT '{}',
    reason TEXT NOT NULL,
    reviewed_by VARCHAR(100) NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
