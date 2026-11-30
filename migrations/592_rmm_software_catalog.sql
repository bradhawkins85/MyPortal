-- phase: expand
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Migration 592: RMM software catalog and deployments beyond Chocolatey.
--
-- A catalog entry is one application with its package ID for each package
-- manager: winget on Windows, apt or dnf on Linux and Homebrew on macOS.
-- company_id NULL is shared by every company (super admins only). Deploying an
-- entry installs, upgrades or uninstalls it on chosen devices through a
-- built-in script; each device's script run is linked so its result shows.

CREATE TABLE IF NOT EXISTS rmm_software_packages (
    id INT AUTO_INCREMENT PRIMARY KEY,
    company_id INT NULL,
    name VARCHAR(255) NOT NULL,
    description TEXT NULL,
    winget_id VARCHAR(128) NULL,
    apt_package VARCHAR(128) NULL,
    dnf_package VARCHAR(128) NULL,
    brew_package VARCHAR(128) NULL,
    brew_cask TINYINT(1) NOT NULL DEFAULT 0,
    created_by_user_id INT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT fk_rmm_software_packages_company FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE INDEX IF NOT EXISTS idx_rmm_software_packages_company ON rmm_software_packages (company_id);

CREATE TABLE IF NOT EXISTS rmm_software_deployments (
    id INT AUTO_INCREMENT PRIMARY KEY,
    package_id INT NULL,
    package_name VARCHAR(255) NOT NULL,
    company_id INT NOT NULL,
    action VARCHAR(16) NOT NULL DEFAULT 'install',
    requested_by_user_id INT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT fk_rmm_software_deployments_package FOREIGN KEY (package_id) REFERENCES rmm_software_packages(id) ON DELETE SET NULL,
    CONSTRAINT fk_rmm_software_deployments_company FOREIGN KEY (company_id) REFERENCES companies(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE INDEX IF NOT EXISTS idx_rmm_software_deployments_company ON rmm_software_deployments (company_id, created_at);

CREATE TABLE IF NOT EXISTS rmm_software_deployment_targets (
    id INT AUTO_INCREMENT PRIMARY KEY,
    deployment_id INT NOT NULL,
    agent_id INT NULL,
    asset_id INT NULL,
    device_name VARCHAR(255) NOT NULL,
    manager VARCHAR(16) NULL,
    run_id INT NULL,
    skipped_reason VARCHAR(255) NULL,
    CONSTRAINT fk_rmm_software_targets_deployment FOREIGN KEY (deployment_id) REFERENCES rmm_software_deployments(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE INDEX IF NOT EXISTS idx_rmm_software_targets_deployment ON rmm_software_deployment_targets (deployment_id);
