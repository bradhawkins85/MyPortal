-- phase: data
-- compatible-from: *
-- compatible-to: *
-- maintenance: false
-- Onboarding and offboarding workflows are always scheduled: a workflow whose
-- time has already passed still runs as soon as the request is approved, so the
-- separate "immediate" kind is retired. Convert any saved immediate workflows.
UPDATE company_onboarding_workflow_policies
SET delay_type = 'scheduled'
WHERE delay_type = 'immediate';
