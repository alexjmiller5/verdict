CREATE TABLE IF NOT EXISTS migration (
  singleton INTEGER PRIMARY KEY CHECK (singleton=1),
  mode TEXT NOT NULL CHECK (mode IN ('empty','importing','fenced','live')),
  digest TEXT,
  expected INTEGER NOT NULL DEFAULT 0,
  high_water INTEGER NOT NULL DEFAULT 0,
  epoch INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO migration (singleton,mode) VALUES (1,'empty');
CREATE UNIQUE INDEX IF NOT EXISTS reviews_portable_id ON reviews(id COLLATE NOCASE);
