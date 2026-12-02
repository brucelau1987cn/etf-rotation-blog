-- Independent exchange observations; each capture is a new version.
CREATE TABLE etf_exchange_share_observations (
    batch_id TEXT NOT NULL CHECK (length(batch_id) = 64 AND batch_id NOT GLOB '*[^0-9a-f]*'),
    source TEXT NOT NULL CHECK (source IN ('SSE', 'SZSE')),
    code TEXT NOT NULL CHECK (length(code) = 6 AND code NOT GLOB '*[^0-9]*'),
    name TEXT NOT NULL CHECK (length(name) BETWEEN 1 AND 160),
    scope TEXT NOT NULL CHECK (scope IN ('formal', 'observation')),
    actual_date TEXT NOT NULL CHECK (length(actual_date) = 10),
    report_date TEXT NOT NULL CHECK (length(report_date) = 10 AND report_date >= actual_date),
    shares INTEGER NOT NULL CHECK (shares BETWEEN 0 AND 9007199254740991),
    status TEXT NOT NULL,
    confirmation_window TEXT,
    notice_verified INTEGER NOT NULL CHECK (notice_verified IN (0, 1)),
    page_number INTEGER NOT NULL CHECK (page_number BETWEEN 1 AND 80),
    page_sha256 TEXT NOT NULL CHECK (length(page_sha256) = 64 AND page_sha256 NOT GLOB '*[^0-9a-f]*'),
    captured_at TEXT NOT NULL CHECK (length(captured_at) = 32 AND report_date <= substr(captured_at, 1, 10)),
    evidence_json TEXT CHECK (evidence_json IS NULL OR (json_valid(evidence_json) AND json_type(evidence_json) = 'array')),
    PRIMARY KEY (batch_id, source, code),
    CHECK (
        (source = 'SSE' AND status = 'daily_published' AND actual_date = report_date
            AND confirmation_window IS NULL AND notice_verified = 0 AND page_number = 1)
        OR (source = 'SZSE' AND (confirmation_window IS NULL OR length(confirmation_window) = 25)
            AND (status = 'provisional' OR (status = 'next_session_window_elapsed' AND notice_verified = 1
                AND confirmation_window IS NOT NULL AND strftime('%s', confirmation_window) IS NOT NULL
                AND strftime('%s', captured_at) IS NOT NULL
                AND strftime('%s', captured_at) >= strftime('%s', confirmation_window))))
    )
) STRICT;

CREATE INDEX etf_exchange_share_time_idx
    ON etf_exchange_share_observations (source, code, actual_date, captured_at DESC);

-- One preferred version per trading date, retaining the full daily series.
CREATE VIEW etf_exchange_share_latest AS
WITH ranked AS (
    SELECT o.*, row_number() OVER (
        PARTITION BY source, code, actual_date
        ORDER BY (status <> 'provisional') DESC, captured_at DESC, batch_id DESC
    ) AS version_rank
    FROM etf_exchange_share_observations AS o
)
SELECT batch_id, source, code, name, scope, actual_date, report_date, shares, status,
       confirmation_window, notice_verified, page_number, page_sha256, captured_at, evidence_json
FROM ranked WHERE version_rank = 1;
