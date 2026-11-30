-- opening-momentum-v2 is isolated; preserve every v1 row and trigger.
-- Apply explicitly through D1 migrations. Public reads never create schema.
CREATE TABLE a_index_opening_predictions_v2 (
  trade_date TEXT NOT NULL CHECK (trade_date >= '2026-11-30'),
  symbol TEXT NOT NULL CHECK (symbol IN ('sh000001','sh000852')),
  phase TEXT NOT NULL CHECK (phase IN ('initial','confirm','final')),
  status TEXT NOT NULL CHECK (status IN ('frozen','missing')),
  record_json TEXT NOT NULL CHECK (json_valid(record_json)),
  PRIMARY KEY (trade_date,symbol,phase)
);
CREATE TABLE a_index_opening_settlements_v2 (
  trade_date TEXT NOT NULL CHECK (trade_date >= '2026-11-30'),
  symbol TEXT NOT NULL CHECK (symbol IN ('sh000001','sh000852')),
  phase TEXT NOT NULL CHECK (phase IN ('initial','confirm','final')),
  actual_json TEXT NOT NULL CHECK (json_valid(actual_json)),
  PRIMARY KEY (trade_date,symbol,phase),
  FOREIGN KEY (trade_date,symbol,phase) REFERENCES a_index_opening_predictions_v2(trade_date,symbol,phase)
);
-- Both the prediction evidence and its independent outcome are append-only.
CREATE TRIGGER a_index_opening_predictions_v2_no_update BEFORE UPDATE ON a_index_opening_predictions_v2
BEGIN SELECT RAISE(ABORT,'immutable prediction'); END;
CREATE TRIGGER a_index_opening_predictions_v2_no_delete BEFORE DELETE ON a_index_opening_predictions_v2
BEGIN SELECT RAISE(ABORT,'immutable prediction'); END;
CREATE TRIGGER a_index_opening_settlements_v2_no_update BEFORE UPDATE ON a_index_opening_settlements_v2
BEGIN SELECT RAISE(ABORT,'immutable settlement'); END;
CREATE TRIGGER a_index_opening_settlements_v2_no_delete BEFORE DELETE ON a_index_opening_settlements_v2
BEGIN SELECT RAISE(ABORT,'immutable settlement'); END;
