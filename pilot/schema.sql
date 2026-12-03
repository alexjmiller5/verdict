CREATE TABLE reviews (
  number INTEGER PRIMARY KEY AUTOINCREMENT,
  id TEXT NOT NULL UNIQUE,
  state TEXT NOT NULL CHECK (json_valid(state)),
  asset_prefix TEXT NOT NULL
);
