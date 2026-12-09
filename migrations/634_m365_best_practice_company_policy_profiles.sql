-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Microsoft 365 Best Practices – per-company policy profile overrides.
-- Some checks are alternatives (for example the two user consent settings);
-- one is chosen globally, and a row here makes a company use another choice
-- for that alternative group without changing any other company.

CREATE TABLE IF NOT EXISTS m365_best_practice_company_policy_profiles (
    id INTEGER PRIMARY KEY AUTO_INCREMENT,
    company_id INT NOT NULL,
    policy_group VARCHAR(100) NOT NULL,
    policy_profile VARCHAR(100) NOT NULL,
    updated_at DATETIME NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_m365_bp_company_policy_profile
    ON m365_best_practice_company_policy_profiles (company_id, policy_group);
