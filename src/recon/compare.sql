-- The whole comparison as one statement. Used by `recon run --sql`.
--
-- It decides exactly what decide_status in compare.py decides, in the same order.
-- The inner SELECT makes one row per loan id: how many rows each system has for it, and the
-- values of each system. The outer SELECT turns that row into a status.
-- (When a system has several rows, MAX picks one of their values; the row is then a
-- DUPLICATE and those values are not used.)

INSERT INTO recon_result
    (run_id, loan_id, status, mismatched_fields, core_fingerprint, ledger_fingerprint)
SELECT
    :run_id,
    loan_id,
    CASE
        WHEN core_rows > 1 OR ledger_rows > 1       THEN 'DUPLICATE'
        WHEN ledger_rows = 0                        THEN 'MISSING_IN_LEDGER'
        WHEN core_rows = 0                          THEN 'MISSING_IN_CORE'
        WHEN core_fingerprint = ledger_fingerprint  THEN 'MATCH'
        ELSE 'MISMATCH'
    END,
    -- The fields that differ, separated by ";". IS NOT treats two missing values as equal.
    CASE WHEN core_rows = 1 AND ledger_rows = 1 THEN
        RTRIM(
               CASE WHEN core_currency      IS NOT ledger_currency      THEN 'currency;'      ELSE '' END
            || CASE WHEN core_principal     IS NOT ledger_principal     THEN 'principal;'     ELSE '' END
            || CASE WHEN core_interest_rate IS NOT ledger_interest_rate THEN 'interest_rate;' ELSE '' END
            || CASE WHEN core_maturity_date IS NOT ledger_maturity_date THEN 'maturity_date;' ELSE '' END
            || CASE WHEN core_status        IS NOT ledger_status        THEN 'status;'        ELSE '' END,
            ';')
    ELSE '' END,
    -- A system with no row, or with several, has no single fingerprint.
    CASE WHEN core_rows = 1   THEN core_fingerprint   END,
    CASE WHEN ledger_rows = 1 THEN ledger_fingerprint END
FROM (
    SELECT
        loan_id,
        SUM(source = 'core')   AS core_rows,
        SUM(source = 'ledger') AS ledger_rows,
        MAX(CASE WHEN source = 'core'   THEN fingerprint   END) AS core_fingerprint,
        MAX(CASE WHEN source = 'ledger' THEN fingerprint   END) AS ledger_fingerprint,
        MAX(CASE WHEN source = 'core'   THEN currency      END) AS core_currency,
        MAX(CASE WHEN source = 'ledger' THEN currency      END) AS ledger_currency,
        MAX(CASE WHEN source = 'core'   THEN principal     END) AS core_principal,
        MAX(CASE WHEN source = 'ledger' THEN principal     END) AS ledger_principal,
        MAX(CASE WHEN source = 'core'   THEN interest_rate END) AS core_interest_rate,
        MAX(CASE WHEN source = 'ledger' THEN interest_rate END) AS ledger_interest_rate,
        MAX(CASE WHEN source = 'core'   THEN maturity_date END) AS core_maturity_date,
        MAX(CASE WHEN source = 'ledger' THEN maturity_date END) AS ledger_maturity_date,
        MAX(CASE WHEN source = 'core'   THEN status        END) AS core_status,
        MAX(CASE WHEN source = 'ledger' THEN status        END) AS ledger_status
    FROM loan_position
    -- A loan with a row that could not be read is left out: without it, it would look missing.
    WHERE loan_id NOT IN (
        SELECT loan_id FROM row_to_investigate WHERE compared = 'no' AND loan_id IS NOT NULL
    )
    GROUP BY loan_id
);
