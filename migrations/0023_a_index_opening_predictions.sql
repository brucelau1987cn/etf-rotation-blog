-- Apply explicitly through D1 migrations. Public reads never create schema.
CREATE TABLE a_index_opening_predictions (
  trade_date TEXT NOT NULL,
  symbol TEXT NOT NULL CHECK (symbol IN ('sh000001','sh000852')),
  phase TEXT NOT NULL CHECK (phase IN ('initial','confirm')),
  status TEXT NOT NULL CHECK (status IN ('frozen','missing')),
  record_json TEXT NOT NULL CHECK (json_valid(record_json)),
  PRIMARY KEY (trade_date,symbol,phase)
);
CREATE TABLE a_index_opening_settlements (
  trade_date TEXT NOT NULL,
  symbol TEXT NOT NULL CHECK (symbol IN ('sh000001','sh000852')),
  phase TEXT NOT NULL CHECK (phase IN ('initial','confirm')),
  actual_json TEXT NOT NULL CHECK (json_valid(actual_json)),
  PRIMARY KEY (trade_date,symbol,phase),
  FOREIGN KEY (trade_date,symbol,phase) REFERENCES a_index_opening_predictions(trade_date,symbol,phase)
);
-- Both the prediction evidence and its independent outcome are append-only.
CREATE TRIGGER a_index_opening_predictions_no_update BEFORE UPDATE ON a_index_opening_predictions
BEGIN SELECT RAISE(ABORT,'immutable prediction'); END;
CREATE TRIGGER a_index_opening_predictions_no_delete BEFORE DELETE ON a_index_opening_predictions
BEGIN SELECT RAISE(ABORT,'immutable prediction'); END;
CREATE TRIGGER a_index_opening_settlements_no_update BEFORE UPDATE ON a_index_opening_settlements
BEGIN SELECT RAISE(ABORT,'immutable settlement'); END;
CREATE TRIGGER a_index_opening_settlements_no_delete BEFORE DELETE ON a_index_opening_settlements
BEGIN SELECT RAISE(ABORT,'immutable settlement'); END;
