CREATE EXTENSION IF NOT EXISTS "pgcrypto";

DO $$ BEGIN
    CREATE TYPE user_role AS ENUM ('SUPER_ADMIN', 'TAX_PREPARER', 'REVIEWER', 'CLIENT_VIEWER');
EXCEPTION WHEN duplicate_object THEN null; END $$;

DO $$ BEGIN
    CREATE TYPE form_type AS ENUM ('24Q', '26Q', '27Q', '27EQ');
EXCEPTION WHEN duplicate_object THEN null; END $$;

DO $$ BEGIN
    CREATE TYPE return_status AS ENUM ('DRAFT', 'VALIDATED', 'FVU_GENERATED', 'FILED', 'REVISED');
EXCEPTION WHEN duplicate_object THEN null; END $$;

CREATE TABLE IF NOT EXISTS tenants (
    tenant_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name VARCHAR(255) NOT NULL,
    gstin_encrypted BYTEA,
    gstin_hash CHAR(64),
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS tenant_users (
    user_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE RESTRICT,
    email VARCHAR(255) NOT NULL,
    role user_role NOT NULL,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (tenant_id, email)
);

CREATE TABLE IF NOT EXISTS tans (
    tan_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE RESTRICT,
    deductor_name VARCHAR(255) NOT NULL,
    deductor_category VARCHAR(10) NOT NULL,
    tan_encrypted BYTEA NOT NULL,
    tan_hash CHAR(64) NOT NULL,
    pan_encrypted BYTEA NOT NULL,
    pan_hash CHAR(64) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (tenant_id, tan_id),
    UNIQUE (tenant_id, tan_hash)
);

CREATE INDEX IF NOT EXISTS idx_tans_tan_hash ON tans(tan_hash);

CREATE TABLE IF NOT EXISTS tds_returns (
    return_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL,
    tan_id UUID NOT NULL,
    financial_year VARCHAR(7) NOT NULL,
    quarter SMALLINT NOT NULL CHECK (quarter BETWEEN 1 AND 4),
    form form_type NOT NULL,
    status return_status NOT NULL DEFAULT 'DRAFT',
    is_correction BOOLEAN NOT NULL DEFAULT FALSE,
    parent_return_id UUID REFERENCES tds_returns(return_id),
    last_ingestion_hash CHAR(64),
    fvu_s3_key TEXT,
    provisional_receipt_no VARCHAR(30),
    filed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    FOREIGN KEY (tenant_id, tan_id) REFERENCES tans(tenant_id, tan_id) ON DELETE RESTRICT,
    UNIQUE (tenant_id, return_id),
    UNIQUE NULLS NOT DISTINCT (tenant_id, tan_id, financial_year, quarter, form, parent_return_id)
);

CREATE TABLE IF NOT EXISTS challans (
    challan_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL,
    tan_id UUID NOT NULL,
    bsr_code CHAR(7) NOT NULL CHECK (bsr_code ~ '^[0-9]{7}$'),
    deposit_date DATE NOT NULL,
    challan_serial_no VARCHAR(5) NOT NULL CHECK (challan_serial_no ~ '^[0-9]{5}$'),
    minor_head VARCHAR(3) NOT NULL CHECK (minor_head IN ('200', '400')),
    tds_amount NUMERIC(15, 2) NOT NULL DEFAULT 0.00 CHECK (tds_amount >= 0),
    surcharge_amount NUMERIC(15, 2) NOT NULL DEFAULT 0.00 CHECK (surcharge_amount >= 0),
    cess_amount NUMERIC(15, 2) NOT NULL DEFAULT 0.00 CHECK (cess_amount >= 0),
    interest_amount NUMERIC(15, 2) NOT NULL DEFAULT 0.00 CHECK (interest_amount >= 0),
    fee_amount NUMERIC(15, 2) NOT NULL DEFAULT 0.00 CHECK (fee_amount >= 0),
    total_deposit_amount NUMERIC(15, 2) GENERATED ALWAYS AS (
        tds_amount + surcharge_amount + cess_amount + interest_amount + fee_amount
    ) STORED,
    allocated_amount NUMERIC(15, 2) NOT NULL DEFAULT 0.00,
    version INTEGER NOT NULL DEFAULT 1,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    FOREIGN KEY (tenant_id, tan_id) REFERENCES tans(tenant_id, tan_id) ON DELETE RESTRICT,
    UNIQUE (tenant_id, challan_id),
    UNIQUE (tan_id, bsr_code, deposit_date, challan_serial_no),
    CONSTRAINT chk_challan_allocation_bounds CHECK (
        allocated_amount >= 0.00 AND 
        allocated_amount <= (tds_amount + surcharge_amount + cess_amount + interest_amount + fee_amount)
    )
);

CREATE TABLE IF NOT EXISTS deductions (
    deduction_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL,
    tan_id UUID NOT NULL,
    return_id UUID NOT NULL,
    challan_id UUID,
    idempotency_key CHAR(64) NOT NULL,
    deductee_name VARCHAR(255) NOT NULL,
    deductee_pan_encrypted BYTEA NOT NULL,
    deductee_pan_hash CHAR(64) NOT NULL,
    deductee_code CHAR(2) NOT NULL CHECK (deductee_code IN ('01', '02')),
    section_code VARCHAR(10) NOT NULL,
    payment_date DATE NOT NULL,
    deduction_date DATE,
    amount_paid NUMERIC(15, 2) NOT NULL CHECK (amount_paid > 0),
    tds_deducted NUMERIC(15, 2) NOT NULL DEFAULT 0.00 CHECK (tds_deducted >= 0),
    surcharge_deducted NUMERIC(15, 2) NOT NULL DEFAULT 0.00 CHECK (surcharge_deducted >= 0),
    cess_deducted NUMERIC(15, 2) NOT NULL DEFAULT 0.00 CHECK (cess_deducted >= 0),
    total_tax_deducted NUMERIC(15, 2) GENERATED ALWAYS AS (
        tds_deducted + surcharge_deducted + cess_deducted
    ) STORED,
    challan_allocated_amount NUMERIC(15, 2) NOT NULL DEFAULT 0.00,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    FOREIGN KEY (tenant_id, return_id) REFERENCES tds_returns(tenant_id, return_id) ON DELETE RESTRICT,
    FOREIGN KEY (tenant_id, challan_id) REFERENCES challans(tenant_id, challan_id) ON DELETE RESTRICT,
    UNIQUE (tenant_id, return_id, idempotency_key),
    CONSTRAINT chk_deduction_challan_consistency CHECK (
        (challan_id IS NULL AND challan_allocated_amount = 0.00) OR
        (challan_id IS NOT NULL AND challan_allocated_amount > 0.00 AND 
         challan_allocated_amount <= (tds_deducted + surcharge_deducted + cess_deducted))
    )
);

CREATE INDEX IF NOT EXISTS idx_deductions_pan_hash ON deductions(tenant_id, deductee_pan_hash);
CREATE INDEX IF NOT EXISTS idx_deductions_challan ON deductions(tenant_id, challan_id);

CREATE TABLE IF NOT EXISTS audit_logs (
    audit_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_id UUID NOT NULL REFERENCES tenants(tenant_id) ON DELETE RESTRICT,
    actor_user_id UUID REFERENCES tenant_users(user_id) ON DELETE RESTRICT,
    actor_ip INET,
    entity_type VARCHAR(50) NOT NULL,
    entity_id UUID NOT NULL,
    action VARCHAR(30) NOT NULL,
    before_state JSONB,
    after_state JSONB,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_audit_logs_tenant_entity ON audit_logs(tenant_id, entity_type, entity_id, recorded_at DESC);

CREATE OR REPLACE FUNCTION prevent_audit_log_mutation()
RETURNS TRIGGER AS $$
BEGIN
    RAISE EXCEPTION 'audit_logs is append-only; UPDATE and DELETE operations are prohibited.';
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_immutable_audit_logs ON audit_logs;
CREATE TRIGGER trg_immutable_audit_logs
BEFORE UPDATE OR DELETE ON audit_logs
FOR EACH ROW EXECUTE FUNCTION prevent_audit_log_mutation();

CREATE OR REPLACE FUNCTION enforce_filed_return_lock()
RETURNS TRIGGER AS $$
DECLARE
    v_status return_status;
BEGIN
    SELECT status INTO v_status 
    FROM tds_returns 
    WHERE return_id = COALESCE(NEW.return_id, OLD.return_id);

    IF v_status IN ('FILED', 'REVISED') THEN
        RAISE EXCEPTION 'Cannot modify deductions belonging to a FILED or REVISED return (%). Create a C1-C9 correction statement instead.', COALESCE(NEW.return_id, OLD.return_id);
    END IF;

    RETURN COALESCE(NEW, OLD);
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_lock_filed_deductions ON deductions;
CREATE TRIGGER trg_lock_filed_deductions
BEFORE INSERT OR UPDATE OR DELETE ON deductions
FOR EACH ROW EXECUTE FUNCTION enforce_filed_return_lock();

ALTER TABLE tenants ENABLE ROW LEVEL SECURITY;
ALTER TABLE tenant_users ENABLE ROW LEVEL SECURITY;
ALTER TABLE tans ENABLE ROW LEVEL SECURITY;
ALTER TABLE tds_returns ENABLE ROW LEVEL SECURITY;
ALTER TABLE challans ENABLE ROW LEVEL SECURITY;
ALTER TABLE deductions ENABLE ROW LEVEL SECURITY;
ALTER TABLE audit_logs ENABLE ROW LEVEL SECURITY;

ALTER TABLE tenants FORCE ROW LEVEL SECURITY;
ALTER TABLE tenant_users FORCE ROW LEVEL SECURITY;
ALTER TABLE tans FORCE ROW LEVEL SECURITY;
ALTER TABLE tds_returns FORCE ROW LEVEL SECURITY;
ALTER TABLE challans FORCE ROW LEVEL SECURITY;
ALTER TABLE deductions FORCE ROW LEVEL SECURITY;
ALTER TABLE audit_logs FORCE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS tenant_isolation_tenants ON tenants;
CREATE POLICY tenant_isolation_tenants ON tenants
    USING (tenant_id = NULLIF(current_setting('app.current_tenant_id', TRUE), '')::UUID);

DROP POLICY IF EXISTS tenant_isolation_users ON tenant_users;
CREATE POLICY tenant_isolation_users ON tenant_users
    USING (tenant_id = NULLIF(current_setting('app.current_tenant_id', TRUE), '')::UUID);

DROP POLICY IF EXISTS tenant_isolation_tans ON tans;
CREATE POLICY tenant_isolation_tans ON tans
    USING (tenant_id = NULLIF(current_setting('app.current_tenant_id', TRUE), '')::UUID);

DROP POLICY IF EXISTS tenant_isolation_returns ON tds_returns;
CREATE POLICY tenant_isolation_returns ON tds_returns
    USING (tenant_id = NULLIF(current_setting('app.current_tenant_id', TRUE), '')::UUID);

DROP POLICY IF EXISTS tenant_isolation_challans ON challans;
CREATE POLICY tenant_isolation_challans ON challans
    USING (tenant_id = NULLIF(current_setting('app.current_tenant_id', TRUE), '')::UUID);

DROP POLICY IF EXISTS tenant_isolation_deductions ON deductions;
CREATE POLICY tenant_isolation_deductions ON deductions
    USING (tenant_id = NULLIF(current_setting('app.current_tenant_id', TRUE), '')::UUID);

DROP POLICY IF EXISTS tenant_isolation_audit_logs ON audit_logs;
CREATE POLICY tenant_isolation_audit_logs ON audit_logs
    USING (tenant_id = NULLIF(current_setting('app.current_tenant_id', TRUE), '')::UUID);
