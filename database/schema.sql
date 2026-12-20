-- Telephone Allowance System - database schema
-- Version 1 of the number-inventory and assignment-history design.
-- Monetary values are stored as integer pesewas.

CREATE TABLE IF NOT EXISTS departments (
    department_id INTEGER PRIMARY KEY,
    department_name TEXT NOT NULL UNIQUE,
    sort_order INTEGER NOT NULL DEFAULT 100,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (length(trim(department_name)) > 0)
);

CREATE TABLE IF NOT EXISTS employees (
    employee_id INTEGER PRIMARY KEY,
    full_name TEXT NOT NULL,
    department_id INTEGER,
    nationality TEXT NOT NULL DEFAULT 'UNKNOWN'
        CHECK (nationality IN ('CHINESE', 'GHANAIAN', 'OTHER', 'UNKNOWN')),
    is_active INTEGER NOT NULL DEFAULT 1
        CHECK (is_active IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (department_id)
        REFERENCES departments(department_id)
        ON DELETE RESTRICT,
    CHECK (length(trim(full_name)) > 0)
);

-- One master row per telephone number, regardless of assignment status.
-- service_status describes the network/service state. AVAILABLE and ASSIGNED
-- are derived from service_status plus the current assignment.
CREATE TABLE IF NOT EXISTS telephone_numbers (
    number_id INTEGER PRIMARY KEY,
    telephone_number TEXT NOT NULL UNIQUE,
    service_status TEXT NOT NULL DEFAULT 'UNKNOWN'
        CHECK (service_status IN ('ACTIVE', 'INACTIVE', 'SUSPENDED', 'RETIRED', 'UNKNOWN')),
    notes TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (length(trim(telephone_number)) > 0)
);

-- Assignment rows are historical. assigned_to IS NULL means current assignment.
-- assigned_from / assigned_to are inclusive dates. NULL assigned_from means
-- the historical start date is not known; do not invent one during migration.
CREATE TABLE IF NOT EXISTS telephone_assignments (
    assignment_id INTEGER PRIMARY KEY,
    telephone_number TEXT NOT NULL,
    employee_id INTEGER NOT NULL,
    monthly_limit_pesewas INTEGER,
    limit_type TEXT NOT NULL DEFAULT 'REVIEW_REQUIRED'
        CHECK (limit_type IN ('FIXED', 'UNLIMITED', 'REVIEW_REQUIRED')),
    assigned_from TEXT,
    assigned_to TEXT,
    assignment_date_basis TEXT NOT NULL DEFAULT 'ASSUMED'
        CHECK (assignment_date_basis IN ('ASSUMED', 'CONFIRMED')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (telephone_number)
        REFERENCES telephone_numbers(telephone_number)
        ON DELETE RESTRICT,
    FOREIGN KEY (employee_id)
        REFERENCES employees(employee_id)
        ON DELETE RESTRICT,
    CHECK (length(trim(telephone_number)) > 0),
    CHECK (monthly_limit_pesewas IS NULL OR monthly_limit_pesewas >= 0),
    CHECK (
        (limit_type = 'FIXED' AND monthly_limit_pesewas IS NOT NULL)
        OR
        (limit_type IN ('UNLIMITED', 'REVIEW_REQUIRED') AND monthly_limit_pesewas IS NULL)
    ),
    CHECK (assigned_from IS NULL OR date(assigned_from) IS NOT NULL),
    CHECK (assigned_to IS NULL OR date(assigned_to) IS NOT NULL),
    CHECK (
        assigned_from IS NULL
        OR assigned_to IS NULL
        OR date(assigned_from) <= date(assigned_to)
    )
);

CREATE TABLE IF NOT EXISTS billing_periods (
    period_id INTEGER PRIMARY KEY,
    period_month TEXT NOT NULL UNIQUE,
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'OPEN'
        CHECK (status IN ('OPEN', 'CLOSED')),
    CHECK (
        date(start_date) IS NOT NULL
        AND date(end_date) IS NOT NULL
        AND date(start_date) <= date(end_date)
    ),
    CHECK (period_month = strftime('%Y-%m', date(start_date)))
);

CREATE TABLE IF NOT EXISTS import_batches (
    import_batch_id INTEGER PRIMARY KEY,
    period_id INTEGER NOT NULL,
    source_file TEXT NOT NULL,
    file_hash TEXT NOT NULL,
    invoice_grand_total_pesewas INTEGER,
    import_status TEXT NOT NULL DEFAULT 'IMPORTED'
        CHECK (import_status IN ('IMPORTED', 'REVIEW_REQUIRED')),
    imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (period_id)
        REFERENCES billing_periods(period_id)
        ON DELETE RESTRICT,
    CHECK (
        invoice_grand_total_pesewas IS NULL
        OR typeof(invoice_grand_total_pesewas) = 'integer'
    ),
    CHECK (length(file_hash) = 64)
);

CREATE TABLE IF NOT EXISTS billing_records (
    billing_record_id INTEGER PRIMARY KEY,
    import_batch_id INTEGER NOT NULL,
    telephone_number TEXT NOT NULL,
    grand_total_pesewas INTEGER NOT NULL,
    source_page INTEGER NOT NULL,
    record_status TEXT NOT NULL DEFAULT 'VALID'
        CHECK (
            record_status IN (
                'VALID',
                'DUPLICATE_REVIEW',
                'UNMATCHED_TELEPHONE',
                'PERIOD_MISMATCH',
                'REVIEW_REQUIRED'
            )
        ),
    FOREIGN KEY (import_batch_id)
        REFERENCES import_batches(import_batch_id)
        ON DELETE RESTRICT,
    UNIQUE (import_batch_id, source_page),
    CHECK (length(trim(telephone_number)) > 0),
    CHECK (typeof(grand_total_pesewas) = 'integer'),
    CHECK (source_page >= 2)
);

CREATE TABLE IF NOT EXISTS import_issues (
    issue_id INTEGER PRIMARY KEY,
    import_batch_id INTEGER NOT NULL,
    source_page INTEGER,
    issue_type TEXT NOT NULL
        CHECK (
            issue_type IN (
                'PAGE_WITHOUT_SUMMARY',
                'EXTRACTION_ERROR',
                'INVOICE_TOTAL_ERROR',
                'INVALID_BILLING_VALUE',
                'DUPLICATE_TELEPHONE'
            )
        ),
    details TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (import_batch_id)
        REFERENCES import_batches(import_batch_id)
        ON DELETE RESTRICT,
    CHECK (source_page IS NULL OR source_page >= 1),
    UNIQUE (import_batch_id, source_page, issue_type)
);

-- Application-level audit trail. old_values/new_values should contain JSON text.
CREATE TABLE IF NOT EXISTS audit_log (
    audit_id INTEGER PRIMARY KEY,
    entity_type TEXT NOT NULL,
    entity_id TEXT,
    action TEXT NOT NULL,
    old_values TEXT,
    new_values TEXT,
    reason TEXT,
    changed_by TEXT NOT NULL DEFAULT 'SYSTEM',
    changed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK (length(trim(entity_type)) > 0),
    CHECK (length(trim(action)) > 0)
);

CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    description TEXT NOT NULL,
    applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_billing_phone
    ON billing_records(telephone_number);
CREATE INDEX IF NOT EXISTS idx_billing_batch
    ON billing_records(import_batch_id);
CREATE INDEX IF NOT EXISTS idx_assignment_employee
    ON telephone_assignments(employee_id);
CREATE INDEX IF NOT EXISTS idx_assignment_phone
    ON telephone_assignments(telephone_number);
CREATE INDEX IF NOT EXISTS idx_assignment_dates
    ON telephone_assignments(assigned_from, assigned_to);
CREATE INDEX IF NOT EXISTS idx_number_service_status
    ON telephone_numbers(service_status);
CREATE INDEX IF NOT EXISTS idx_employee_department
    ON employees(department_id);
CREATE INDEX IF NOT EXISTS idx_audit_entity
    ON audit_log(entity_type, entity_id, changed_at);

-- A number may have many historical assignments, but only one current assignment.
CREATE UNIQUE INDEX IF NOT EXISTS idx_one_current_assignment_per_number
    ON telephone_assignments(telephone_number)
    WHERE assigned_to IS NULL;

-- Convenience view for the application. Known service states take precedence;
-- an existing assignment remains visible even if the network state is UNKNOWN.
CREATE VIEW IF NOT EXISTS v_telephone_number_inventory AS
SELECT
    tn.number_id,
    tn.telephone_number,
    tn.service_status,
    CASE
        WHEN tn.service_status = 'RETIRED' THEN 'RETIRED'
        WHEN tn.service_status = 'SUSPENDED' THEN 'SUSPENDED'
        WHEN tn.service_status = 'INACTIVE' THEN 'INACTIVE'
        WHEN current_assignment.assignment_id IS NOT NULL THEN 'ASSIGNED'
        WHEN tn.service_status = 'ACTIVE' THEN 'AVAILABLE'
        ELSE 'UNKNOWN'
    END AS operational_status,
    current_assignment.assignment_id,
    current_assignment.employee_id,
    e.full_name AS employee_name,
    e.department_id,
    d.department_name,
    tn.notes,
    tn.created_at,
    tn.updated_at
FROM telephone_numbers tn
LEFT JOIN telephone_assignments current_assignment
    ON current_assignment.telephone_number = tn.telephone_number
   AND current_assignment.assigned_to IS NULL
LEFT JOIN employees e
    ON e.employee_id = current_assignment.employee_id
LEFT JOIN departments d
    ON d.department_id = e.department_id;

-- =====================================================
-- 8. EMPLOYEE ROSTER IMPORT HISTORY
-- =====================================================

CREATE TABLE IF NOT EXISTS employee_roster_imports (
    roster_import_id INTEGER PRIMARY KEY,
    source_filename TEXT NOT NULL,
    file_hash TEXT NOT NULL,
    imported_by TEXT NOT NULL,
    imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    status TEXT NOT NULL DEFAULT 'COMPLETED'
        CHECK (status IN ('COMPLETED', 'FAILED')),
    employee_rows INTEGER NOT NULL DEFAULT 0,
    employees_created INTEGER NOT NULL DEFAULT 0,
    existing_employees INTEGER NOT NULL DEFAULT 0,
    assignment_rows INTEGER NOT NULL DEFAULT 0,
    assignments_created INTEGER NOT NULL DEFAULT 0,
    limit_changes INTEGER NOT NULL DEFAULT 0,
    review_count INTEGER NOT NULL DEFAULT 0,
    CHECK (length(file_hash) = 64)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_employee_roster_completed_file_hash
ON employee_roster_imports(file_hash)
WHERE status = 'COMPLETED';

CREATE TABLE IF NOT EXISTS employee_roster_import_rows (
    roster_import_row_id INTEGER PRIMARY KEY,
    roster_import_id INTEGER NOT NULL,
    sheet_name TEXT NOT NULL,
    source_row INTEGER NOT NULL,
    original_values TEXT,
    final_values TEXT,
    outcome TEXT NOT NULL,
    details TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (roster_import_id)
        REFERENCES employee_roster_imports(roster_import_id)
        ON DELETE RESTRICT
);

CREATE INDEX IF NOT EXISTS idx_roster_import_rows_batch
ON employee_roster_import_rows(roster_import_id, sheet_name, source_row);

-- =====================================================
-- 9. EFFECTIVE-DATED ALLOWANCE LIMIT HISTORY
-- =====================================================

CREATE TABLE IF NOT EXISTS telephone_assignment_limits (
    limit_change_id INTEGER PRIMARY KEY,
    assignment_id INTEGER NOT NULL,
    effective_from_month TEXT NOT NULL,
    limit_type TEXT NOT NULL
        CHECK (limit_type IN ('FIXED', 'UNLIMITED', 'REVIEW_REQUIRED')),
    monthly_limit_pesewas INTEGER,
    reason TEXT NOT NULL,
    roster_import_id INTEGER,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (assignment_id)
        REFERENCES telephone_assignments(assignment_id)
        ON DELETE RESTRICT,
    FOREIGN KEY (roster_import_id)
        REFERENCES employee_roster_imports(roster_import_id)
        ON DELETE RESTRICT,
    CHECK (length(effective_from_month) = 7),
    CHECK (monthly_limit_pesewas IS NULL OR monthly_limit_pesewas >= 0),
    CHECK (
        (limit_type = 'FIXED' AND monthly_limit_pesewas IS NOT NULL)
        OR
        (limit_type IN ('UNLIMITED', 'REVIEW_REQUIRED') AND monthly_limit_pesewas IS NULL)
    ),
    CHECK (length(trim(reason)) > 0),
    UNIQUE (assignment_id, effective_from_month)
);

CREATE INDEX IF NOT EXISTS idx_assignment_limit_month
ON telephone_assignment_limits(assignment_id, effective_from_month);

INSERT OR IGNORE INTO schema_migrations (version, description)
VALUES (2, 'Employee roster imports and effective-dated telephone assignment allowance limits');
